#!/usr/bin/env python3
"""Cross-platform Warm DevBox Pool & interactive desktop control bridge.

Architecture & Security Guardrails:
- Supports both Linux (ubuntu-24.04, headless or Xvfb+openbox+Lavapipe desktop) and Windows (windows-2025).
- Enforces CARGO_INCREMENTAL=1 while preserving allowlisted local sccache client env (RUSTC_WRAPPER, SCCACHE_SERVER_PORT, SCCACHE_DIR) and stripping all server/cloud secrets.
- Listens strictly on 127.0.0.1:<port> with a cryptographically random Bearer token.
- Communicates via github-relay (default, zero external deps) or ephemeral cloudflared HTTPS quick tunnel.
- NEVER prints the tunnel URL or Bearer token to stdout/stderr (safe on public proxy workers).
- Publishes session & pool metadata ONLY to TARGET_REPO's private draft release
  (`tag_name = "ci-live-sessions"`, `draft = true`) and deletes its assets on exit.
- Implements Warm DevBox Pool state machine (`idle` | `leased` | `draining`), atomic lease acquire/release,
  source cleanup preserving `target/`, smart idle shutdown (paused during active `/exec`), and 330m draining.
- Strips sensitive CI tokens from all `/exec` and `/app` child process environments.
"""
from __future__ import annotations

import base64
import concurrent.futures
import collections
import gzip
import difflib
import hashlib
import io
import hmac
import http.cookies
import http.server
import live_desktop_media
from live_desktop_media import (
    DEFAULT_RECORD_FPS,
    DEFAULT_RECORD_MAX_SEC,
    DEFAULT_VNC_COOKIE_TTL_SEC,
    DEFAULT_VNC_IDLE_TIMEOUT_SEC,
    DEFAULT_VNC_LEASE_TTL_SEC,
    DEFAULT_VNC_OTK_TTL_SEC,
    DEFAULT_VNC_PORT,
    MAX_RECORD_DOWNLOAD_BYTES,
    MAX_RECORD_SIZE_BYTES,
    RECORD_CONTENT_TYPES,
    STREAM_CHUNK_BYTES,
    VNC_WS_PING_INTERVAL_SEC,
    bridge_websocket_to_tcp,
    build_ffmpeg_record_cmd,
    build_ffmpeg_transcode_cmd,
    build_tightvnc_share_cmd,
    build_x11vnc_cmd,
    compose_compare_collage,
    compute_ws_accept,
    desktop_wait_stable,
    find_ffmpeg_binary,
    find_novnc_dir,
    find_tvnserver_binary,
    render_debug_overlay,
    resolve_capture_region,
)
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

SESSION_RELEASE_TAG = "ci-live-sessions"
SESSION_RELEASE_NAME = "CI Live Desktop Sessions (Private Ephemeral Handshakes)"
CLOUDFLARED_WIN_URL = (
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
)
CLOUDFLARED_LINUX_URL = (
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"
)
TUNNEL_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
SENSITIVE_ENV_EXACT = {
    "TARGET_TOKEN",
    "TARGET_APP_ID",
    "TARGET_APP_PRIVATE_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "ACTIONS_RUNTIME_TOKEN",
    "ACTIONS_CACHE_URL",
    "ACTIONS_RESULTS_URL",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "LIVE_DESKTOP_TOKEN",
    "SCCACHE_BUCKET",
    "SCCACHE_ENDPOINT",
    "SCCACHE_GHA_ENABLED",
    "SCCACHE_GHA_CACHE_URL",
    "SCCACHE_GHA_RUNTIME_TOKEN",
}
SENSITIVE_ENV_PREFIXES = ("AWS_", "R2_", "SCCACHE_", "SCCACHE_S3_", "CLOUDFLARE_")
SCCACHE_CLIENT_ENV_ALLOWLIST = {
    "RUSTC_WRAPPER",
    "SCCACHE_SERVER_PORT",
    "SCCACHE_DIR",
    "SCCACHE_ALLOW_INCREMENTAL",
}
UA = "ci-worker-live-desktop/2.0"

DEFAULT_EXEC_MAX_BYTES = 32768
MAX_EXEC_PAGE_BYTES = 262144
MAX_FS_READ_BYTES = 262144
MAX_FS_ARTIFACT_BYTES = 4 * 1024 * 1024
MAX_DELTA_PATCH_BYTES = 16 * 1024 * 1024
MAX_DELTA_UNTRACKED_BYTES = 16 * 1024 * 1024
MAX_DELTA_UNTRACKED_FILES = 500
EXEC_OUTPUT_HISTORY_LIMIT = 20
MIN_FREE_DISK_BYTES = 6 * 1024 * 1024 * 1024  # 6 GiB floor before LRU workspace eviction
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def validate_repo_slug(repo: str) -> str:
    slug = (repo or "").strip()
    if not REPO_SLUG_RE.fullmatch(slug):
        raise ValueError(f"Invalid repository slug: {repo!r} (expected 'owner/repo')")
    owner, name = slug.split("/", 1)
    if owner in (".", "..") or name in (".", "..") or ".." in slug:
        raise ValueError(f"Invalid repository slug (path traversal): {repo!r}")
    return slug
DEFAULT_LEASE_TTL_SEC = 1800
DEFAULT_DRAIN_GRACE_SEC = 600


def _read_file_bytes(path: str) -> bytes | None:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _build_cargo_lock_diff_gz_b64(
    pre_bytes: bytes | None,
    post_bytes: bytes | None,
    *,
    max_gz_bytes: int = 524288,
) -> str | None:
    if pre_bytes is None or post_bytes is None or pre_bytes == post_bytes:
        return None
    try:
        pre_norm = pre_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        post_norm = post_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        if pre_norm == post_norm:
            return None
        pre_lines = pre_norm.splitlines(keepends=True)
        post_lines = post_norm.splitlines(keepends=True)
    except UnicodeDecodeError:
        return None
    diff_text = "".join(
        difflib.unified_diff(
            pre_lines,
            post_lines,
            fromfile="a/Cargo.lock",
            tofile="b/Cargo.lock",
        )
    )
    if not diff_text:
        return None
    gz = gzip.compress(diff_text.encode("utf-8"))
    if len(gz) > max_gz_bytes:
        return None
    return base64.b64encode(gz).decode("ascii")


def _sha256_file(path: str) -> str | None:
    if not os.path.isfile(path):
        return None
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def detect_default_os_mode() -> str:
    return "windows" if sys.platform == "win32" else "linux"


def build_sanitized_env(
    extra_env: dict[str, str] | None = None,
    *,
    enforce_incremental: bool = True,
) -> dict[str, str]:
    """Return a copy of os.environ with CI/server secrets stripped while keeping local sccache client env."""
    clean: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if ku in SCCACHE_CLIENT_ENV_ALLOWLIST:
            clean[k] = v
            continue
        if ku in SENSITIVE_ENV_EXACT or ku.startswith(SENSITIVE_ENV_PREFIXES):
            continue
        clean[k] = v
    clean["PYTHONUTF8"] = "1"
    clean.setdefault("CARGO_PROFILE_DEV_DEBUG", "0")
    clean.setdefault("CARGO_PROFILE_TEST_DEBUG", "0")
    clean.setdefault("CARGO_TERM_QUIET", "true")
    clean.setdefault("CARGO_TERM_PROGRESS_WHEN", "never")
    clean.setdefault("NEXTEST_STATUS_LEVEL", "slow")
    clean.setdefault("NEXTEST_FINAL_STATUS_LEVEL", "flaky")
    clean.setdefault("NEXTEST_SHOW_PROGRESS", "none")
    clean.setdefault("NEXTEST_NO_INPUT_HANDLER", "1")
    if enforce_incremental:
        clean["CARGO_INCREMENTAL"] = "1"
        clean.setdefault("SCCACHE_ALLOW_INCREMENTAL", "1")
    if extra_env:
        for k, v in extra_env.items():
            key_str = str(k)
            ku = key_str.upper()
            if ku not in SCCACHE_CLIENT_ENV_ALLOWLIST and (
                ku in SENSITIVE_ENV_EXACT or ku.startswith(SENSITIVE_ENV_PREFIXES)
            ):
                continue
            clean[key_str] = str(v)
    return clean


def redact_sensitive(text: str, *, secrets_to_mask: list[str]) -> str:
    masked = text
    for s in secrets_to_mask:
        if s:
            masked = masked.replace(s, "***REDACTED***")
    return masked


def _parse_rate_limit_headers(headers) -> dict[str, int | None]:
    if not headers:
        return {"remaining": None, "reset": None, "retry_after": None}
    def _to_int(key: str) -> int | None:
        val = headers.get(key)
        if val is None:
            return None
        try:
            return int(str(val).strip())
        except ValueError:
            return None
    return {
        "remaining": _to_int("X-RateLimit-Remaining"),
        "reset": _to_int("X-RateLimit-Reset"),
        "retry_after": _to_int("Retry-After"),
    }


def _gh_api_conditional(
    method: str,
    url: str,
    token: str,
    *,
    etag: str | None = None,
    body: bytes | None = None,
    content_type: str = "application/json",
    timeout: int = 30,
) -> tuple[int, dict | list | None, str | None, dict[str, int | None]]:
    """Perform a GitHub REST API call supporting If-None-Match (304 costs 0 primary rate limit)."""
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            new_etag = resp.headers.get("ETag") or etag
            rl = _parse_rate_limit_headers(resp.headers)
            data = json.loads(raw.decode("utf-8")) if raw else None
            return resp.status, data, new_etag, rl
    except urllib.error.HTTPError as err:
        if err.code == 304:
            new_etag = (err.headers.get("ETag") if err.headers else None) or etag
            rl = _parse_rate_limit_headers(err.headers)
            return 304, None, new_etag, rl
        raise


def _gh_api(
    method: str,
    url: str,
    token: str,
    *,
    body: bytes | None = None,
    content_type: str = "application/json",
    timeout: int = 30,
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
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))


def _list_session_draft_releases(repo: str, token: str) -> list[dict]:
    """Return all `ci-live-sessions` draft releases sorted oldest-first (lowest id)."""
    releases = _gh_api(
        "GET",
        f"https://api.github.com/repos/{repo}/releases?per_page=100",
        token,
    ) or []
    matched = [
        rel for rel in releases
        if rel.get("tag_name") == SESSION_RELEASE_TAG and rel.get("draft")
    ]
    matched.sort(key=lambda r: int(r.get("id") or 0))
    return matched


def ensure_session_draft_release(repo: str, token: str) -> dict:
    """Find or create the canonical (oldest) private draft release `ci-live-sessions`."""
    matched = _list_session_draft_releases(repo, token)
    if matched:
        canonical = matched[0]
        # Best-effort cleanup of empty duplicate draft releases created by concurrent cold starts.
        for dup in matched[1:]:
            if not (dup.get("assets") or []):
                try:
                    _gh_api(
                        "DELETE",
                        f"https://api.github.com/repos/{repo}/releases/{dup['id']}",
                        token,
                    )
                except Exception:
                    pass
        return canonical
    payload = json.dumps(
        {
            "tag_name": SESSION_RELEASE_TAG,
            "name": SESSION_RELEASE_NAME,
            "body": "Private ephemeral live-devbox & desktop session handshakes. Assets are auto-deleted on exit.",
            "draft": True,
            "prerelease": False,
        }
    ).encode("utf-8")
    created = _gh_api(
        "POST",
        f"https://api.github.com/repos/{repo}/releases",
        token,
        body=payload,
    )
    assert isinstance(created, dict)
    return created


def publish_handshake_asset(
    repo: str,
    token: str,
    asset_name: str,
    handshake: dict,
) -> int:
    """Upload handshake JSON to TARGET_REPO's private draft release and return asset_id."""
    release = ensure_session_draft_release(repo, token)
    for existing in release.get("assets") or []:
        if existing.get("name") == asset_name:
            try:
                _gh_api(
                    "DELETE",
                    f"https://api.github.com/repos/{repo}/releases/assets/{existing['id']}",
                    token,
                )
            except Exception:
                pass
    upload_tmpl = str(release.get("upload_url") or "")
    upload_base = upload_tmpl.split("{", 1)[0]
    enriched = dict(handshake)
    if release.get("id") is not None:
        enriched.setdefault("release_id", release["id"])
    if release.get("node_id"):
        enriched.setdefault("release_node_id", release["node_id"])
    if upload_base:
        enriched.setdefault("upload_base", upload_base)
    upload_url = f"{upload_base}?name={urllib.parse.quote(asset_name)}"
    data = json.dumps(enriched, ensure_ascii=False, indent=2).encode("utf-8")
    uploaded = _gh_api(
        "POST",
        upload_url,
        token,
        body=data,
        content_type="application/json",
    )
    assert isinstance(uploaded, dict)
    return int(uploaded["id"])


def delete_handshake_asset(repo: str, token: str, asset_id: int | None) -> None:
    if not asset_id:
        return
    try:
        _gh_api(
            "DELETE",
            f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}",
            token,
        )
    except Exception:
        pass


def _run_pwsh(script: str, *, timeout: int = 30, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        raise RuntimeError("PowerShell (pwsh/powershell) is not available on this platform.")
    proc = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env or build_sanitized_env(),
    )
    return proc.returncode, proc.stdout, proc.stderr


def _run_x11_cmd(argv: list[str], *, timeout: int = 20) -> tuple[int, str, str]:
    env = build_sanitized_env()
    if not env.get("DISPLAY"):
        env["DISPLAY"] = os.environ.get("LIVE_DESKTOP_DISPLAY", ":99")
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr


# ---------------------------------------------------------------------------
# Windows desktop backend (Win32 + UIA)
# ---------------------------------------------------------------------------


def win_list_screens() -> list[dict]:
    if sys.platform != "win32":
        return []
    ps = r"""
Add-Type -AssemblyName System.Windows.Forms
$out = @()
foreach ($s in [System.Windows.Forms.Screen]::AllScreens) {
    $out += @{
        device = $s.DeviceName
        primary = $s.Primary
        x = $s.Bounds.X
        y = $s.Bounds.Y
        width = $s.Bounds.Width
        height = $s.Bounds.Height
        work_x = $s.WorkingArea.X
        work_y = $s.WorkingArea.Y
        work_width = $s.WorkingArea.Width
        work_height = $s.WorkingArea.Height
    }
}
$out | ConvertTo-Json -Compress -AsArray
"""
    rc, out, err = _run_pwsh(ps, timeout=15)
    if rc != 0:
        raise RuntimeError(f"Failed to enumerate screens: {err.strip()}")
    return json.loads(out.strip() or "[]")


def win_capture_screenshot(
    *,
    mode: str = "desktop",
    hwnd: int | None = None,
    x: int | None = None,
    y: int | None = None,
    w: int | None = None,
    h: int | None = None,
) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Windows screenshot backend requires a Windows runner.")
    fd, tmp_png = tempfile.mkstemp(prefix="ci_shot_", suffix=".png")
    os.close(fd)
    try:
        ps = rf"""
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class ShotWin32 {{
    [StructLayout(LayoutKind.Sequential)]
    public struct RECT {{ public int Left, Top, Right, Bottom; }}
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
}}
"@
$mode = "{mode}"
$hwndVal = {int(hwnd) if hwnd is not None else 0}
$cx = {int(x) if x is not None else -999999}
$cy = {int(y) if y is not None else -999999}
$cw = {int(w) if w is not None else 0}
$ch = {int(h) if h is not None else 0}

if ($mode -eq "window" -and $hwndVal -ne 0) {{
    $r = New-Object ShotWin32+RECT
    if (-not [ShotWin32]::GetWindowRect([IntPtr]$hwndVal, [ref]$r)) {{ throw "GetWindowRect failed" }}
    $cx = $r.Left; $cy = $r.Top; $cw = [Math]::Max(1, $r.Right - $r.Left); $ch = [Math]::Max(1, $r.Bottom - $r.Top)
}} elseif ($mode -match "^display([1-9][0-9]*)$") {{
    $idx = [int]$Matches[1] - 1
    $screens = [System.Windows.Forms.Screen]::AllScreens
    if ($idx -ge $screens.Length) {{ throw "Display index out of range" }}
    $b = $screens[$idx].Bounds
    $cx = $b.X; $cy = $b.Y; $cw = $b.Width; $ch = $b.Height
}} elseif ($cw -gt 0 -and $ch -gt 0 -and $cx -gt -999999 -and $cy -gt -999999) {{
    # explicit rect
}} else {{
    $vs = [System.Windows.Forms.SystemInformation]::VirtualScreen
    $cx = $vs.X; $cy = $vs.Y; $cw = $vs.Width; $ch = $vs.Height
}}

$bmp = New-Object System.Drawing.Bitmap($cw, $ch)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($cx, $cy, 0, 0, $bmp.Size)
$bmp.Save("{tmp_png}", [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose(); $bmp.Dispose()
"""
        rc, _, err = _run_pwsh(ps, timeout=20)
        if rc != 0:
            raise RuntimeError(f"Screenshot failed: {err.strip()}")
        with open(tmp_png, "rb") as fh:
            return fh.read()
    finally:
        if os.path.exists(tmp_png):
            os.remove(tmp_png)


def win_window_action(payload: dict) -> dict:
    if sys.platform != "win32":
        raise RuntimeError("Windows window backend requires a Windows runner.")
    action = str(payload.get("action") or "list").strip().lower()
    hwnd = int(payload.get("hwnd") or payload.get("window_id") or 0)
    x = int(payload.get("x") or 0)
    y = int(payload.get("y") or 0)
    w = int(payload.get("width") or payload.get("w") or 0)
    h = int(payload.get("height") or payload.get("h") or 0)
    ps = rf"""
$ErrorActionPreference = "Stop"
Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public class WinMgmt {{
    [StructLayout(LayoutKind.Sequential)]
    public struct RECT {{ public int Left, Top, Right, Bottom; }}
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);
    [DllImport("user32.dll")] public static extern int GetWindowTextLength(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
    [DllImport("user32.dll")] public static extern uint GetDpiForWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] public static extern bool MoveWindow(IntPtr hWnd, int X, int Y, int nWidth, int nHeight, bool bRepaint);
    [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
    [DllImport("dwmapi.dll")] public static extern int DwmGetWindowAttribute(IntPtr hwnd, int dwAttribute, out RECT pvAttribute, int cbAttribute);

    public static List<IntPtr> ListVisible() {{
        var list = new List<IntPtr>();
        EnumWindows((h, l) => {{
            if (IsWindowVisible(h) && GetWindowTextLength(h) > 0) list.Add(h);
            return true;
        }}, IntPtr.Zero);
        return list;
    }}
}}
"@

$action = "{action}"
$target = [IntPtr]{hwnd}

if ($action -eq "list") {{
    $fg = [WinMgmt]::GetForegroundWindow()
    $res = @()
    foreach ($h in [WinMgmt]::ListVisible()) {{
        $len = [WinMgmt]::GetWindowTextLength($h)
        $sb = New-Object System.Text.StringBuilder ($len + 1)
        [WinMgmt]::GetWindowText($h, $sb, $sb.Capacity) | Out-Null
        [uint32]$pidVal = 0
        [WinMgmt]::GetWindowThreadProcessId($h, [ref]$pidVal) | Out-Null
        $r = New-Object WinMgmt+RECT
        [WinMgmt]::GetWindowRect($h, [ref]$r) | Out-Null
        $ext = New-Object WinMgmt+RECT
        [WinMgmt]::DwmGetWindowAttribute($h, 9, [ref]$ext, [System.Runtime.InteropServices.Marshal]::SizeOf($ext)) | Out-Null
        $dpi = [WinMgmt]::GetDpiForWindow($h)
        $res += @{{
            hwnd = [int64]$h
            pid = [int]$pidVal
            title = $sb.ToString()
            foreground = ($h -eq $fg)
            dpi = [int]$dpi
            rect = @($r.Left, $r.Top, $r.Right, $r.Bottom)
            dwm_ext = @($ext.Left, $ext.Top, $ext.Right, $ext.Bottom)
        }}
    }}
    @{{ ok = $true; windows = $res }} | ConvertTo-Json -Depth 4 -Compress
}} else {{
    if ($target -eq [IntPtr]::Zero) {{ throw "hwnd is required for action $action" }}
    switch ($action) {{
        "focus"    {{ [WinMgmt]::SetForegroundWindow($target) | Out-Null }}
        "maximize" {{ [WinMgmt]::ShowWindow($target, 3) | Out-Null }}
        "restore"  {{ [WinMgmt]::ShowWindow($target, 9) | Out-Null }}
        "minimize" {{ [WinMgmt]::ShowWindow($target, 6) | Out-Null }}
        "move"     {{ [WinMgmt]::MoveWindow($target, {x}, {y}, {w}, {h}, $true) | Out-Null }}
        "close"    {{ [WinMgmt]::PostMessage($target, 0x0010, [IntPtr]::Zero, [IntPtr]::Zero) | Out-Null }}
        default    {{ throw "Unknown window action: $action" }}
    }}
    Start-Sleep -Milliseconds 150
    $r = New-Object WinMgmt+RECT
    [WinMgmt]::GetWindowRect($target, [ref]$r) | Out-Null
    @{{ ok = $true; action = $action; hwnd = [int64]$target; rect = @($r.Left, $r.Top, $r.Right, $r.Bottom) }} | ConvertTo-Json -Compress
}}
"""
    rc, out, err = _run_pwsh(ps, timeout=15)
    if rc != 0:
        raise RuntimeError(f"Window action failed: {err.strip()}")
    return json.loads(out.strip() or "{}")


def win_uia_tree(
    *,
    hwnd: int | None = None,
    max_depth: int = 5,
    max_nodes: int = 200,
) -> dict:
    """Inspect Windows UI Automation tree for a given HWND (or current foreground window)."""
    if sys.platform != "win32":
        raise RuntimeError("UI Automation tree inspection is only supported on Windows runners.")
    depth = min(max(int(max_depth), 1), 12)
    limit = min(max(int(max_nodes), 1), 1000)
    hwnd_val = int(hwnd) if hwnd else 0
    ps = rf"""
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class UiaWin32 {{
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
}}
"@
$target = [IntPtr]{hwnd_val}
if ($target -eq [IntPtr]::Zero) {{
    $target = [UiaWin32]::GetForegroundWindow()
}}
if ($target -eq [IntPtr]::Zero) {{
    throw "No foreground window available for UIA inspection"
}}
$root = [System.Windows.Automation.AutomationElement]::FromHandle($target)
if (-not $root) {{
    throw "AutomationElement.FromHandle returned null"
}}

$maxDepth = {depth}
$maxNodes = {limit}
$nodes = New-Object System.Collections.Generic.List[object]
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker

function Walk-Node($el, $d) {{
    if (-not $el -or $nodes.Count -ge $maxNodes -or $d -gt $maxDepth) {{ return }}
    try {{
        $c = $el.Current
        $r = $c.BoundingRectangle
        $rectArr = if ([double]::IsInfinity($r.X) -or [double]::IsNaN($r.X)) {{ $null }} else {{
            @([int][Math]::Round($r.X), [int][Math]::Round($r.Y), [int][Math]::Round($r.Width), [int][Math]::Round($r.Height))
        }}
        $nodes.Add(@{{
            depth = $d
            name = $c.Name
            automation_id = $c.AutomationId
            control_type = $c.ControlType.ProgrammaticName
            class_name = $c.ClassName
            enabled = $c.IsEnabled
            offscreen = $c.IsOffscreen
            focused = $c.HasKeyboardFocus
            rect = $rectArr
        }})
    }} catch {{ return }}
    if ($d -lt $maxDepth -and $nodes.Count -lt $maxNodes) {{
        $child = $null
        try {{ $child = $walker.GetFirstChild($el) }} catch {{ $child = $null }}
        while ($child -and $nodes.Count -lt $maxNodes) {{
            Walk-Node $child ($d + 1)
            try {{ $child = $walker.GetNextSibling($child) }} catch {{ $child = $null }}
        }}
    }}
}}

Walk-Node $root 0
@{{
    ok = $true
    hwnd = [int64]$target
    count = $nodes.Count
    truncated = ($nodes.Count -ge $maxNodes)
    nodes = $nodes
}} | ConvertTo-Json -Depth 5 -Compress
"""
    rc, out, err = _run_pwsh(ps, timeout=25)
    if rc != 0:
        raise RuntimeError(f"UIA inspection failed: {err.strip()}")
    return json.loads(out.strip() or "{}")


def win_input_action(payload: dict) -> dict:
    if sys.platform != "win32":
        raise RuntimeError("Windows input backend requires a Windows runner.")
    action = str(payload.get("action") or "").strip().lower()
    x = int(payload.get("x") or 0)
    y = int(payload.get("y") or 0)
    to_x = int(payload.get("to_x") if payload.get("to_x") is not None else x)
    to_y = int(payload.get("to_y") if payload.get("to_y") is not None else y)
    delta = int(payload.get("delta") or 0)
    keys_b64 = base64.b64encode(str(payload.get("keys") or payload.get("text") or "").encode("utf-8")).decode("ascii")
    ps = rf"""
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class InputWin32 {{
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
    [DllImport("user32.dll")] public static extern void mouse_event(uint dwFlags, uint dx, uint dy, int dwData, UIntPtr dwExtraInfo);
}}
"@
$action = "{action}"
$text = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String("{keys_b64}"))
switch ($action) {{
    "move" {{ [InputWin32]::SetCursorPos({x}, {y}) | Out-Null }}
    "click" {{
        [InputWin32]::SetCursorPos({x}, {y}) | Out-Null
        Start-Sleep -Milliseconds 40
        [InputWin32]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
        [InputWin32]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
    }}
    "double_click" {{
        [InputWin32]::SetCursorPos({x}, {y}) | Out-Null
        Start-Sleep -Milliseconds 40
        [InputWin32]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
        [InputWin32]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
        Start-Sleep -Milliseconds 60
        [InputWin32]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
        [InputWin32]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
    }}
    "right_click" {{
        [InputWin32]::SetCursorPos({x}, {y}) | Out-Null
        Start-Sleep -Milliseconds 40
        [InputWin32]::mouse_event(0x0008, 0, 0, 0, [UIntPtr]::Zero)
        [InputWin32]::mouse_event(0x0010, 0, 0, 0, [UIntPtr]::Zero)
    }}
    "drag" {{
        [InputWin32]::SetCursorPos({x}, {y}) | Out-Null
        Start-Sleep -Milliseconds 40
        [InputWin32]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
        Start-Sleep -Milliseconds 50
        [InputWin32]::SetCursorPos({to_x}, {to_y}) | Out-Null
        Start-Sleep -Milliseconds 50
        [InputWin32]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
    }}
    "wheel" {{
        [InputWin32]::SetCursorPos({x}, {y}) | Out-Null
        [InputWin32]::mouse_event(0x0800, 0, 0, {delta}, [UIntPtr]::Zero)
    }}
    "keys" {{
        [System.Windows.Forms.SendKeys]::SendWait($text)
    }}
    default {{ throw "Unknown input action: $action" }}
}}
@{{ ok = $true; action = $action }} | ConvertTo-Json -Compress
"""
    rc, out, err = _run_pwsh(ps, timeout=15)
    if rc != 0:
        raise RuntimeError(f"Input action failed: {err.strip()}")
    return json.loads(out.strip() or "{}")


# ---------------------------------------------------------------------------
# Linux desktop backend (X11: Xvfb + openbox + scrot + xdotool + wmctrl)
# ---------------------------------------------------------------------------


def linux_list_screens() -> list[dict]:
    display = os.environ.get("DISPLAY") or os.environ.get("LIVE_DESKTOP_DISPLAY") or ":99"
    if not shutil.which("xdpyinfo"):
        return []
    rc, out, _ = _run_x11_cmd(["xdpyinfo"], timeout=10)
    if rc != 0:
        return []
    m = re.search(r"dimensions:\s+(\d+)x(\d+)\s+pixels", out)
    if not m:
        return []
    w, h = int(m.group(1)), int(m.group(2))
    return [
        {
            "device": display,
            "primary": True,
            "x": 0,
            "y": 0,
            "width": w,
            "height": h,
            "work_x": 0,
            "work_y": 0,
            "work_width": w,
            "work_height": h,
        }
    ]


def linux_capture_screenshot(
    *,
    mode: str = "desktop",
    hwnd: int | None = None,
    x: int | None = None,
    y: int | None = None,
    w: int | None = None,
    h: int | None = None,
) -> bytes:
    scrot_bin = shutil.which("scrot")
    import_bin = shutil.which("import")
    if not scrot_bin and not import_bin:
        raise RuntimeError("Linux screenshot requires 'scrot' or ImageMagick 'import'.")

    fd, tmp_png = tempfile.mkstemp(prefix="ci_shot_", suffix=".png")
    os.close(fd)
    try:
        if mode == "window" and hwnd:
            if import_bin:
                argv = [import_bin, "-window", hex(int(hwnd)), tmp_png]
            else:
                if shutil.which("wmctrl"):
                    _run_x11_cmd(["wmctrl", "-i", "-a", hex(int(hwnd))], timeout=10)
                    time.sleep(0.1)
                argv = [scrot_bin, "-o", "-u", tmp_png]
        elif w and h and x is not None and y is not None:
            if scrot_bin:
                argv = [scrot_bin, "-o", "-a", f"{int(x)},{int(y)},{int(w)},{int(h)}", tmp_png]
            else:
                argv = [import_bin, "-window", "root", "-crop", f"{int(w)}x{int(h)}+{int(x)}+{int(y)}", tmp_png]
        else:
            if scrot_bin:
                argv = [scrot_bin, "-o", tmp_png]
            else:
                argv = [import_bin, "-window", "root", tmp_png]

        rc, _, err = _run_x11_cmd(argv, timeout=20)
        if rc != 0:
            raise RuntimeError(f"Linux screenshot failed: {err.strip()}")
        with open(tmp_png, "rb") as fh:
            return fh.read()
    finally:
        if os.path.exists(tmp_png):
            os.remove(tmp_png)


def _parse_linux_window_id(raw: object) -> int:
    if isinstance(raw, int):
        return raw
    s = str(raw or "").strip()
    if not s:
        return 0
    return int(s, 16) if s.lower().startswith("0x") else int(s)


def linux_window_action(payload: dict) -> dict:
    action = str(payload.get("action") or "list").strip().lower()
    win_id = _parse_linux_window_id(payload.get("hwnd") or payload.get("window_id") or 0)
    x = int(payload.get("x") or 0)
    y = int(payload.get("y") or 0)
    w = int(payload.get("width") or payload.get("w") or 0)
    h = int(payload.get("height") or payload.get("h") or 0)

    if action == "list":
        wmctrl_bin = shutil.which("wmctrl")
        if not wmctrl_bin:
            raise RuntimeError("Linux window listing requires 'wmctrl'.")
        rc, out, err = _run_x11_cmd([wmctrl_bin, "-lGp"], timeout=10)
        if rc != 0:
            raise RuntimeError(f"wmctrl -lGp failed: {err.strip()}")
        active_id = 0
        if shutil.which("xdotool"):
            arc, aout, _ = _run_x11_cmd(["xdotool", "getactivewindow"], timeout=5)
            if arc == 0 and aout.strip().isdigit():
                active_id = int(aout.strip())
        windows = []
        for line in out.splitlines():
            parts = line.split(None, 8)
            if len(parts) < 8:
                continue
            wid_hex = parts[0]
            try:
                wid_int = int(wid_hex, 16)
                pid = int(parts[2])
                wx, wy, ww, wh = int(parts[3]), int(parts[4]), int(parts[5]), int(parts[6])
            except ValueError:
                continue
            title = parts[8] if len(parts) >= 9 else ""
            windows.append(
                {
                    "hwnd": wid_int,
                    "window_id": wid_hex,
                    "pid": pid,
                    "title": title,
                    "foreground": (wid_int == active_id),
                    "rect": [wx, wy, wx + ww, wy + wh],
                }
            )
        return {"ok": True, "windows": windows}

    if not win_id:
        raise ValueError(f"hwnd / window_id is required for action {action}")
    hex_id = hex(win_id)

    if action == "focus":
        if shutil.which("wmctrl"):
            rc, _, err = _run_x11_cmd(["wmctrl", "-i", "-a", hex_id], timeout=10)
        elif shutil.which("xdotool"):
            rc, _, err = _run_x11_cmd(["xdotool", "windowactivate", "--sync", str(win_id)], timeout=10)
        else:
            raise RuntimeError("Linux window focus requires 'wmctrl' or 'xdotool'.")
    elif action == "maximize":
        rc, _, err = _run_x11_cmd(["wmctrl", "-i", "-r", hex_id, "-b", "add,maximized_vert,maximized_horz"], timeout=10)
    elif action == "restore":
        rc, _, err = _run_x11_cmd(["wmctrl", "-i", "-r", hex_id, "-b", "remove,maximized_vert,maximized_horz"], timeout=10)
    elif action == "minimize":
        rc, _, err = _run_x11_cmd(["xdotool", "windowminimize", str(win_id)], timeout=10)
    elif action == "move":
        rc, _, err = _run_x11_cmd(["wmctrl", "-i", "-r", hex_id, "-e", f"0,{x},{y},{w},{h}"], timeout=10)
    elif action == "close":
        rc, _, err = _run_x11_cmd(["wmctrl", "-i", "-c", hex_id], timeout=10)
    else:
        raise ValueError(f"Unknown window action: {action}")

    if rc != 0:
        raise RuntimeError(f"Linux window action '{action}' failed: {err.strip()}")
    return {"ok": True, "action": action, "hwnd": win_id, "window_id": hex_id}


def linux_input_action(payload: dict) -> dict:
    xdotool_bin = shutil.which("xdotool")
    if not xdotool_bin:
        raise RuntimeError("Linux input simulation requires 'xdotool'.")
    action = str(payload.get("action") or "").strip().lower()
    x = int(payload.get("x") or 0)
    y = int(payload.get("y") or 0)
    to_x = int(payload.get("to_x") if payload.get("to_x") is not None else x)
    to_y = int(payload.get("to_y") if payload.get("to_y") is not None else y)
    delta = int(payload.get("delta") or 0)
    text = str(payload.get("keys") or payload.get("text") or "")
    key_combo = str(payload.get("key_combo") or "").strip()

    if action == "move":
        argv = [xdotool_bin, "mousemove", str(x), str(y)]
    elif action == "click":
        argv = [xdotool_bin, "mousemove", str(x), str(y), "click", "1"]
    elif action == "double_click":
        argv = [xdotool_bin, "mousemove", str(x), str(y), "click", "--repeat", "2", "--delay", "60", "1"]
    elif action == "right_click":
        argv = [xdotool_bin, "mousemove", str(x), str(y), "click", "3"]
    elif action == "drag":
        argv = [
            xdotool_bin,
            "mousemove",
            str(x),
            str(y),
            "mousedown",
            "1",
            "mousemove",
            "--sync",
            str(to_x),
            str(to_y),
            "mouseup",
            "1",
        ]
    elif action == "wheel":
        btn = "4" if delta >= 0 else "5"
        clicks = max(1, min(abs(delta) // 120 or 1, 20))
        argv = [xdotool_bin, "mousemove", str(x), str(y), "click", "--repeat", str(clicks), btn]
    elif action == "keys":
        if key_combo:
            argv = [xdotool_bin, "key", key_combo]
        else:
            argv = [xdotool_bin, "type", "--delay", "20", "--", text]
    else:
        raise ValueError(f"Unknown input action: {action}")

    rc, _, err = _run_x11_cmd(argv, timeout=15)
    if rc != 0:
        raise RuntimeError(f"Linux input action '{action}' failed: {err.strip()}")
    return {"ok": True, "action": action}


# ---------------------------------------------------------------------------
# Unified cross-platform desktop dispatchers
# ---------------------------------------------------------------------------


def desktop_list_screens() -> list[dict]:
    if sys.platform == "win32":
        return win_list_screens()
    return linux_list_screens()


def desktop_capture_screenshot(
    *,
    mode: str = "desktop",
    hwnd: int | None = None,
    x: int | None = None,
    y: int | None = None,
    w: int | None = None,
    h: int | None = None,
) -> bytes:
    if sys.platform == "win32":
        return win_capture_screenshot(mode=mode, hwnd=hwnd, x=x, y=y, w=w, h=h)
    return linux_capture_screenshot(mode=mode, hwnd=hwnd, x=x, y=y, w=w, h=h)


def desktop_burst_screenshot(payload: dict) -> dict:
    """Capture a rapid sequence of desktop/display/window PNG frames for animation/flicker checks."""
    count = min(max(int(payload.get("count") or 5), 1), 15)
    interval_ms = min(max(int(payload.get("interval_ms") or 250), 50), 5000)
    mode = str(payload.get("mode") or "desktop").strip()
    hwnd = _parse_linux_window_id(payload.get("hwnd") or payload.get("window_id")) or None
    x = int(payload["x"]) if payload.get("x") is not None else None
    y = int(payload["y"]) if payload.get("y") is not None else None
    w = int(payload["w"]) if payload.get("w") is not None else None
    h = int(payload["h"]) if payload.get("h") is not None else None

    frames = []
    prev_bytes = None
    for idx in range(count):
        t0 = time.time()
        png = desktop_capture_screenshot(mode=mode, hwnd=hwnd, x=x, y=y, w=w, h=h)
        changed = (prev_bytes is None) or (png != prev_bytes)
        prev_bytes = png
        frames.append(
            {
                "index": idx,
                "ts_ms": int(t0 * 1000),
                "bytes": len(png),
                "changed_from_prev": changed,
                "png_b64": base64.b64encode(png).decode("ascii"),
            }
        )
        if idx + 1 < count:
            elapsed_ms = (time.time() - t0) * 1000.0
            sleep_sec = max(0.0, (interval_ms - elapsed_ms) / 1000.0)
            if sleep_sec > 0:
                time.sleep(sleep_sec)
    return {
        "ok": True,
        "mode": mode,
        "count": len(frames),
        "interval_ms": interval_ms,
        "frames": frames,
    }


# Backward-compatible alias
win_burst_screenshot = desktop_burst_screenshot


def desktop_window_action(payload: dict) -> dict:
    if sys.platform == "win32":
        return win_window_action(payload)
    return linux_window_action(payload)


def desktop_input_action(payload: dict) -> dict:
    if sys.platform == "win32":
        return win_input_action(payload)
    return linux_input_action(payload)


def _configure_linux_exec_child() -> None:
    """Isolate Linux /exec child in its own session and raise oom_score_adj so OOM never kills Runner.Worker."""
    os.setsid()
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="utf-8") as fh:
            fh.write("500")
    except OSError:
        pass


def _terminate_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


@dataclass
class ManagedApp:
    app_id: str
    cmd: str
    proc: subprocess.Popen
    stdout_path: str
    stderr_path: str
    started_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        rc = self.proc.poll()
        return {
            "app_id": self.app_id,
            "pid": self.proc.pid,
            "cmd": self.cmd,
            "running": rc is None,
            "exit_code": rc,
            "uptime_sec": round(time.time() - self.started_at, 2),
        }


class PoolConflictError(Exception):
    """Raised when a pool lease operation conflicts with current pool state (HTTP 409)."""

    def __init__(self, message: str, extra: dict | None = None) -> None:
        super().__init__(message)
        self.extra = extra or {}


class BridgeState:
    def __init__(
        self,
        *,
        workspace_dir: str,
        bearer_token: str,
        idle_timeout_sec: int,
        max_duration_sec: int,
        target_repo: str = "",
        target_token: str = "",
        os_mode: str = "",
        enable_desktop: bool | None = None,
        runner_label: str = "",
        run_id: str = "local",
        enforce_incremental: bool = True,
        drain_grace_sec: int = DEFAULT_DRAIN_GRACE_SEC,
        on_metadata_change: Callable[[dict], None] | None = None,
        worker_repo: str = "",
        registry_repo: str = "",
        token_getter: Callable[[str], str] | None = None,
        workspaces_root: str = "",
        min_free_disk_bytes: int = MIN_FREE_DISK_BYTES,
        cache_dir: str | None = None,
        tunnel_url: str = "",
        ensure_tunnel_fn: Callable[[], str] | None = None,
        vnc_port: int = DEFAULT_VNC_PORT,
        novnc_dir: str = "",
        vnc_idle_timeout_sec: int = DEFAULT_VNC_IDLE_TIMEOUT_SEC,
    ) -> None:
        self.workspace_dir = os.path.abspath(workspace_dir)
        self.home_workspace_dir = self.workspace_dir
        self.bearer_token = bearer_token
        self.idle_timeout_sec = max(1, int(idle_timeout_sec))
        self.max_duration_sec = max(1, int(max_duration_sec))
        self.target_repo = target_repo.strip()
        self.home_repo = self.target_repo
        self.active_repo = self.target_repo
        self.target_token = target_token
        self.worker_repo = worker_repo.strip()
        self.registry_repo = (registry_repo or self.target_repo).strip()
        self.token_getter = token_getter
        self.workspaces_root = (
            os.path.abspath(workspaces_root)
            if workspaces_root
            else os.path.join(os.path.dirname(self.home_workspace_dir), "workspaces")
        )
        self.min_free_disk_bytes = max(0, int(min_free_disk_bytes))
        self.os_mode = (os_mode or detect_default_os_mode()).strip().lower()
        self.enable_desktop = (self.os_mode == "windows") if enable_desktop is None else bool(enable_desktop)
        self.runner_label = runner_label or ("windows-2025" if self.os_mode == "windows" else "ubuntu-24.04")
        self.run_id = run_id
        self.enforce_incremental = bool(enforce_incremental)
        self.drain_grace_sec = max(1, int(drain_grace_sec))
        self.on_metadata_change = on_metadata_change

        self.started_at = time.time()
        self.last_activity_at = self.started_at
        self.shutdown_event = threading.Event()
        self.shutdown_reason = ""
        self.lock = threading.Lock()
        self.apps: dict[str, ManagedApp] = {}
        self.active_execs: dict[str, subprocess.Popen] = {}
        self.exec_outputs: collections.OrderedDict[str, dict] = collections.OrderedDict()
        self.log_dir = tempfile.mkdtemp(prefix="ci_live_apps_")
        self.repo_workspaces: dict[str, dict] = {}
        if self.home_repo:
            self.repo_workspaces[self.home_repo] = {
                "path": self.home_workspace_dir,
                "last_used": self.started_at,
                "is_home": True,
            }

        # Warm DevBox Pool state machine
        self.pool_state: str = "idle"  # idle | leased | draining
        self.lease_owner: str = ""
        self.lease_id: str = ""
        self.lease_expires_at: int = 0
        self.lease_ttl_sec: int = DEFAULT_LEASE_TTL_SEC
        self.max_duration_reached: bool = False
        self.draining_since: float = 0.0

        # Screen recording, /input trajectory history, and on-demand Web VNC state
        self.cache_dir = cache_dir
        self.tunnel_url = (tunnel_url or "").rstrip("/")
        self.ensure_tunnel_fn = ensure_tunnel_fn
        self.input_history: collections.deque = collections.deque(maxlen=50)
        self.record_dir = tempfile.mkdtemp(prefix="ci_live_rec_")
        self.recordings: dict[str, dict] = {}
        self.active_rec_id: str = ""

        self.vnc_port = int(vnc_port)
        self.novnc_dir = novnc_dir
        self.vnc_idle_timeout_sec = max(1, int(vnc_idle_timeout_sec))
        self.vnc_proc: subprocess.Popen | None = None
        self.vnc_running: bool = False
        self.vnc_passwd_file: str = ""
        self.vnc_password: str = ""
        self.vnc_otks: dict[str, dict] = {}
        self.vnc_sessions: dict[str, dict] = {}
        self.vnc_ws_connections: set = set()
        self.vnc_lease_id: str = ""
        self.vnc_owner: str = ""
        self.vnc_started_at: float = 0.0
        self.vnc_last_activity_at: float = 0.0

    def capabilities(self) -> dict:
        return {
            "repo": self.active_repo,
            "home_repo": self.home_repo,
            "worker_repo": self.worker_repo,
            "registry_repo": self.registry_repo,
            "warm_repos": sorted(self.repo_workspaces.keys()),
            "federated": True,
            "os": self.os_mode,
            "desktop": self.enable_desktop,
            "runner": self.runner_label,
        }

    def pool_metadata(self) -> dict:
        with self.lock:
            return {
                "run_id": self.run_id,
                "pool_state": self.pool_state,
                "capabilities": self.capabilities(),
                "lease_owner": self.lease_owner,
                "lease_id": self.lease_id,
                "lease_expires_at": self.lease_expires_at,
                "max_duration_reached": self.max_duration_reached,
                "idle_timeout_sec": self.idle_timeout_sec,
                "max_duration_sec": self.max_duration_sec,
                "started_at": int(self.started_at),
            }

    def _notify_metadata_change(self) -> None:
        cb = self.on_metadata_change
        if not cb:
            return
        try:
            cb(self.pool_metadata())
        except Exception as exc:
            print(f"Warn: failed to publish pool metadata update: {exc}", file=sys.stderr, flush=True)

    def touch(self) -> None:
        with self.lock:
            self.last_activity_at = time.time()

    def active_exec_count(self) -> int:
        with self.lock:
            return len(self.active_execs)

    def request_shutdown(self, reason: str) -> None:
        with self.lock:
            if not self.shutdown_reason:
                self.shutdown_reason = reason
        self.shutdown_event.set()

    def enter_draining(self) -> bool:
        """Transition pool_state to 'draining' when soft max_duration is reached."""
        changed = False
        with self.lock:
            if not self.max_duration_reached:
                self.max_duration_reached = True
                self.pool_state = "draining"
                self.draining_since = time.time()
                changed = True
        if changed:
            self._notify_metadata_change()
        return changed

    def _clean_workspace_preserve_target(self) -> dict:
        """Clean tracked & untracked source files while preserving target/ incremental build artifacts."""
        git_dir = os.path.join(self.workspace_dir, ".git")
        if not os.path.exists(git_dir):
            return {"cleaned": False, "reason": "not_a_git_repo", "target_preserved": True}
        env = build_sanitized_env({"GIT_TERMINAL_PROMPT": "0"}, enforce_incremental=self.enforce_incremental)
        r1 = subprocess.run(
            ["git", "reset", "--hard", "HEAD"],
            cwd=self.workspace_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if r1.returncode != 0:
            raise RuntimeError(f"git reset --hard failed: {r1.stderr.strip()}")
        # -fd without -x preserves gitignored files, and -e target explicitly protects target/ even if unignored
        r2 = subprocess.run(
            ["git", "clean", "-fd", "-e", "target", "-e", "target/", "-e", ".cargo", "-e", ".cargo/"],
            cwd=self.workspace_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if r2.returncode != 0:
            raise RuntimeError(f"git clean -fd failed: {r2.stderr.strip()}")
        return {
            "cleaned": True,
            "target_preserved": True,
            "clean_output": r2.stdout.strip(),
        }

    def reclaim_expired_lease_if_needed(self) -> bool:
        """Auto-reclaim expired lease back to idle when no exec or active Web VNC session is running."""
        should_reclaim = False
        with self.lock:
            now = time.time()
            vnc_active = self._has_active_vnc_activity_locked(now)
            if (
                self.pool_state == "leased"
                and self.lease_expires_at > 0
                and now >= self.lease_expires_at
                and len(self.active_execs) == 0
                and not vnc_active
            ):
                should_reclaim = True
        if not should_reclaim:
            return False
        self.stop_vnc(reason="lease_reclaimed")
        self.stop_active_recording()
        self.stop_all_apps(remove_log_dir=False)
        try:
            self._clean_workspace_preserve_target()
        except Exception as exc:
            print(f"Warn: workspace clean on lease reclaim failed: {exc}", file=sys.stderr, flush=True)
        with self.lock:
            if self.pool_state == "leased" and time.time() >= self.lease_expires_at:
                self.pool_state = "draining" if self.max_duration_reached else "idle"
                self.lease_owner = ""
                self.lease_id = ""
                self.lease_expires_at = 0
                self.lease_ttl_sec = DEFAULT_LEASE_TTL_SEC
        self._notify_metadata_change()
        return True

    def pool_acquire(self, payload: dict) -> dict:
        owner = str(payload.get("owner") or "").strip()
        if not owner:
            raise ValueError("'owner' is required to acquire a pool lease.")
        ttl_sec = min(max(int(payload.get("lease_ttl_sec") or DEFAULT_LEASE_TTL_SEC), 5), 21600)
        req_caps = payload.get("capabilities") if isinstance(payload.get("capabilities"), dict) else {}

        # Check capability constraints first (os/desktop always strict; repo strict only when requested)
        caps = self.capabilities()
        strict_repo = bool(payload.get("strict_repo", False))
        for key in ("os", "desktop"):
            if key in req_caps and req_caps[key] is not None and req_caps[key] != "":
                if caps.get(key) != req_caps[key]:
                    raise PoolConflictError(
                        f"Capability mismatch on '{key}': expected {req_caps[key]!r}, got {caps.get(key)!r}",
                        {"capabilities": caps, "pool_state": self.pool_state},
                    )
        req_repo = str(req_caps.get("repo") or "").strip()
        if req_repo and strict_repo:
            warm = caps.get("warm_repos") or []
            if caps.get("repo") != req_repo and req_repo not in warm:
                raise PoolConflictError(
                    f"Capability mismatch on 'repo': expected {req_repo!r}, warm={warm!r}",
                    {"capabilities": caps, "pool_state": self.pool_state},
                )

        # Reclaim if an existing lease has already expired
        self.reclaim_expired_lease_if_needed()

        now = time.time()
        with self.lock:
            if self.pool_state == "draining" or self.max_duration_reached:
                raise PoolConflictError(
                    "Worker is draining due to max_duration_reached.",
                    {"pool_state": "draining", "max_duration_reached": True},
                )
            if self.pool_state == "leased":
                if self.lease_owner == owner:
                    self.lease_ttl_sec = ttl_sec
                    self.lease_expires_at = int(now + ttl_sec)
                    self.last_activity_at = now
                    res = {
                        "ok": True,
                        "renewed": True,
                        "pool_state": self.pool_state,
                        "lease_owner": self.lease_owner,
                        "lease_id": self.lease_id,
                        "lease_expires_at": self.lease_expires_at,
                        "capabilities": caps,
                        "max_duration_reached": self.max_duration_reached,
                        "remaining_lifetime_sec": max(0, int(self.max_duration_sec - (now - self.started_at))),
                    }
                else:
                    raise PoolConflictError(
                        f"Worker already leased by {self.lease_owner!r}.",
                        {
                            "pool_state": self.pool_state,
                            "lease_owner": self.lease_owner,
                            "lease_expires_at": self.lease_expires_at,
                        },
                    )
            else:
                self.pool_state = "leased"
                self.lease_owner = owner
                self.lease_id = f"lease-{secrets.token_hex(6)}"
                self.lease_ttl_sec = ttl_sec
                self.lease_expires_at = int(now + ttl_sec)
                self.last_activity_at = now
                res = {
                    "ok": True,
                    "renewed": False,
                    "pool_state": self.pool_state,
                    "lease_owner": self.lease_owner,
                    "lease_id": self.lease_id,
                    "lease_expires_at": self.lease_expires_at,
                    "capabilities": caps,
                    "max_duration_reached": self.max_duration_reached,
                    "remaining_lifetime_sec": max(0, int(self.max_duration_sec - (now - self.started_at))),
                }
        self._notify_metadata_change()
        return res

    def pool_heartbeat(self, payload: dict) -> dict:
        owner = str(payload.get("owner") or "").strip()
        ttl_sec = min(max(int(payload.get("lease_ttl_sec") or DEFAULT_LEASE_TTL_SEC), 5), 21600)
        now = time.time()
        with self.lock:
            if self.pool_state == "draining" or self.max_duration_reached:
                raise PoolConflictError(
                    "Worker is draining due to max_duration_reached.",
                    {"pool_state": "draining", "max_duration_reached": True},
                )
            if self.pool_state != "leased":
                raise PoolConflictError("Worker is not currently leased.", {"pool_state": self.pool_state})
            if owner and self.lease_owner != owner:
                raise PoolConflictError(
                    f"Lease belongs to {self.lease_owner!r}, not {owner!r}.",
                    {"pool_state": self.pool_state, "lease_owner": self.lease_owner},
                )
            self.lease_ttl_sec = ttl_sec
            self.lease_expires_at = int(now + ttl_sec)
            self.last_activity_at = now
            res = {
                "ok": True,
                "renewed": True,
                "pool_state": self.pool_state,
                "lease_owner": self.lease_owner,
                "lease_id": self.lease_id,
                "lease_ttl_sec": ttl_sec,
                "lease_expires_at": self.lease_expires_at,
                "max_duration_reached": self.max_duration_reached,
            }
        self._notify_metadata_change()
        return res

    def pool_release(self, payload: dict) -> dict:
        owner = str(payload.get("owner") or "").strip()
        force = bool(payload.get("force", False))
        clean = bool(payload.get("clean", True))

        with self.lock:
            if self.pool_state == "leased" and owner and not force and self.lease_owner != owner:
                raise PoolConflictError(
                    f"Cannot release lease owned by {self.lease_owner!r} as {owner!r}.",
                    {"pool_state": self.pool_state, "lease_owner": self.lease_owner},
                )

        self.stop_vnc(reason="pool_release")
        self.stop_active_recording()
        self.stop_all_apps(remove_log_dir=False)
        clean_info = self._clean_workspace_preserve_target() if clean else {"cleaned": False, "target_preserved": True}

        with self.lock:
            self.pool_state = "draining" if self.max_duration_reached else "idle"
            self.lease_owner = ""
            self.lease_id = ""
            self.lease_expires_at = 0
            self.lease_ttl_sec = DEFAULT_LEASE_TTL_SEC
            self.last_activity_at = time.time()
            res = {
                "ok": True,
                "pool_state": self.pool_state,
                "max_duration_reached": self.max_duration_reached,
                **clean_info,
            }
        self._notify_metadata_change()
        return res

    def set_idle_timeout(self, payload: dict) -> dict:
        if "idle_timeout_sec" in payload and payload["idle_timeout_sec"] is not None:
            sec = int(payload["idle_timeout_sec"])
            if sec < 1 or sec > 10800:
                raise ValueError(f"idle_timeout_sec must be between 1 and 10800, got {sec}")
        elif "idle_timeout_minutes" in payload and payload["idle_timeout_minutes"] is not None:
            mins = int(payload["idle_timeout_minutes"])
            if mins < 1 or mins > 180:
                raise ValueError(f"idle_timeout_minutes must be between 1 and 180, got {mins}")
            sec = mins * 60
        else:
            raise ValueError("'idle_timeout_minutes' or 'idle_timeout_sec' is required.")
        with self.lock:
            self.idle_timeout_sec = sec
            self.last_activity_at = time.time()
        self._notify_metadata_change()
        return {
            "ok": True,
            "idle_timeout_sec": sec,
            "idle_timeout_minutes": round(sec / 60.0, 2),
            "max_duration_reached": self.max_duration_reached,
        }

    def stop_all_apps(self, *, remove_log_dir: bool = True) -> None:
        with self.lock:
            items = list(self.apps.values())
            if not remove_log_dir:
                self.apps.clear()
        for app in items:
            if app.proc.poll() is None:
                try:
                    app.proc.terminate()
                    app.proc.wait(timeout=3)
                except Exception:
                    try:
                        app.proc.kill()
                    except Exception:
                        pass
        if remove_log_dir:
            shutil.rmtree(self.log_dir, ignore_errors=True)

    def start_app(self, payload: dict) -> dict:
        cmd = str(payload.get("cmd") or "").strip()
        if not cmd:
            raise ValueError("'cmd' is required to start an app.")
        app_id = str(payload.get("app_id") or f"app-{secrets.token_hex(3)}").strip()
        cwd_rel = str(payload.get("cwd") or "").strip()
        cwd = self._resolve_workspace_path(cwd_rel) if cwd_rel else self.workspace_dir
        extra_env = payload.get("env") if isinstance(payload.get("env"), dict) else None
        env = build_sanitized_env(extra_env, enforce_incremental=self.enforce_incremental)

        os.makedirs(self.log_dir, exist_ok=True)
        stdout_path = os.path.join(self.log_dir, f"{app_id}.stdout.log")
        stderr_path = os.path.join(self.log_dir, f"{app_id}.stderr.log")
        out_fh = open(stdout_path, "wb")
        err_fh = open(stderr_path, "wb")

        if sys.platform == "win32":
            shell_exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
            argv = [shell_exe, "-NoProfile", "-Command", cmd]
        else:
            argv = ["bash", "-lc", cmd]

        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdout=out_fh,
            stderr=err_fh,
        )
        out_fh.close()
        err_fh.close()
        managed = ManagedApp(app_id=app_id, cmd=cmd, proc=proc, stdout_path=stdout_path, stderr_path=stderr_path)
        with self.lock:
            self.apps[app_id] = managed
        return managed.to_dict()

    def get_app_logs(self, app_id: str, tail_bytes: int = 16384) -> dict:
        with self.lock:
            app = self.apps.get(app_id)
        if not app:
            raise KeyError(f"Unknown app_id: {app_id}")

        def _tail(path: str) -> str:
            if not os.path.exists(path):
                return ""
            with open(path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - tail_bytes))
                return fh.read().decode("utf-8", errors="replace")

        res = app.to_dict()
        res["stdout"] = _tail(app.stdout_path)
        res["stderr"] = _tail(app.stderr_path)
        return res

    def stop_app(self, app_id: str) -> dict:
        with self.lock:
            app = self.apps.get(app_id)
        if not app:
            raise KeyError(f"Unknown app_id: {app_id}")
        if app.proc.poll() is None:
            app.proc.terminate()
            try:
                app.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                app.proc.kill()
                app.proc.wait(timeout=3)
        return app.to_dict()

    def _resolve_workspace_path(self, rel_path: str) -> str:
        if not rel_path:
            return self.workspace_dir
        if os.path.isabs(rel_path):
            raise ValueError(f"Absolute paths are not allowed: {rel_path!r}")
        ws_real = os.path.realpath(self.workspace_dir)
        candidate = os.path.realpath(os.path.join(ws_real, rel_path))
        if candidate != ws_real and not candidate.startswith(ws_real + os.sep):
            raise ValueError(f"Path escapes workspace boundary: {rel_path!r}")
        return candidate

    def _slice_output(self, text: str, *, offset: int | None, max_bytes: int) -> tuple[str, int, bool]:
        total = len(text)
        if offset is not None:
            start = max(0, min(int(offset), total))
            chunk = text[start : start + max_bytes]
            truncated = (start + len(chunk)) < total or start > 0
            return chunk, total, truncated
        if total <= max_bytes:
            return text, total, False
        return text[-max_bytes:], total, True

    def kill_exec(self, exec_id: str = "") -> dict:
        killed = []
        with self.lock:
            if exec_id:
                proc = self.active_execs.get(exec_id)
                targets = [(exec_id, proc)] if proc else []
            else:
                targets = list(self.active_execs.items())
        for eid, proc in targets:
            _terminate_process_tree(proc)
            killed.append(eid)
        return {"ok": True, "killed": killed}

    def get_exec_output_page(
        self,
        *,
        exec_id: str,
        stream: str = "stdout",
        offset: int = 0,
        limit: int = DEFAULT_EXEC_MAX_BYTES,
    ) -> dict:
        if stream not in ("stdout", "stderr"):
            raise ValueError("stream must be 'stdout' or 'stderr'")
        lim = min(max(int(limit), 1), MAX_EXEC_PAGE_BYTES)
        off = max(0, int(offset))
        with self.lock:
            record = self.exec_outputs.get(exec_id)
        if not record:
            raise KeyError(f"Unknown exec_id: {exec_id}")
        full_text = record[stream]
        total = len(full_text)
        chunk = full_text[off : off + lim]
        next_off = off + len(chunk)
        return {
            "ok": True,
            "exec_id": exec_id,
            "stream": stream,
            "offset": off,
            "limit": lim,
            "total_chars": total,
            "has_more": next_off < total,
            "next_offset": next_off,
            "data": chunk,
        }

    def run_exec(self, payload: dict) -> dict:
        action = str(payload.get("action") or "run").strip().lower()
        if action == "kill":
            return self.kill_exec(str(payload.get("exec_id") or "").strip())
        if action == "page":
            return self.get_exec_output_page(
                exec_id=str(payload.get("exec_id") or "").strip(),
                stream=str(payload.get("stream") or "stdout").strip().lower(),
                offset=int(payload.get("offset") or 0),
                limit=int(payload.get("limit") or payload.get("max_bytes") or DEFAULT_EXEC_MAX_BYTES),
            )

        cmd = str(payload.get("cmd") or "").strip()
        if not cmd:
            raise ValueError("'cmd' is required.")
        timeout = min(max(int(payload.get("timeout_sec") or 120), 1), 1800)
        max_bytes = min(max(int(payload.get("max_bytes") or DEFAULT_EXEC_MAX_BYTES), 64), MAX_EXEC_PAGE_BYTES)
        offset = int(payload["offset"]) if payload.get("offset") is not None else None
        cwd_rel = str(payload.get("cwd") or "").strip()
        cwd = self._resolve_workspace_path(cwd_rel) if cwd_rel else self.workspace_dir
        extra_env = payload.get("env") if isinstance(payload.get("env"), dict) else None
        env = build_sanitized_env(extra_env, enforce_incremental=self.enforce_incremental)

        if sys.platform == "win32":
            shell_exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
            argv = [shell_exe, "-NoProfile", "-Command", cmd]
            popen_kwargs: dict = {}
        else:
            argv = ["bash", "-lc", cmd]
            popen_kwargs = {"preexec_fn": _configure_linux_exec_child}

        exec_id = str(payload.get("exec_id") or f"exec-{secrets.token_hex(4)}").strip()
        t0 = time.time()
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_kwargs,
        )
        with self.lock:
            self.active_execs[exec_id] = proc

        timed_out = False
        try:
            full_out, full_err = proc.communicate(timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_tree(proc)
            try:
                full_out, full_err = proc.communicate(timeout=5)
            except Exception:
                full_out, full_err = "", ""
            rc = -1
        finally:
            with self.lock:
                self.active_execs.pop(exec_id, None)
                self.last_activity_at = time.time()
                self.exec_outputs[exec_id] = {"stdout": full_out or "", "stderr": full_err or ""}
                while len(self.exec_outputs) > EXEC_OUTPUT_HISTORY_LIMIT:
                    self.exec_outputs.popitem(last=False)

        out_chunk, out_total, out_trunc = self._slice_output(full_out or "", offset=offset, max_bytes=max_bytes)
        err_chunk, err_total, err_trunc = self._slice_output(full_err or "", offset=offset, max_bytes=max_bytes)
        return {
            "ok": (not timed_out),
            "exec_id": exec_id,
            "exit_code": rc,
            "timed_out": timed_out,
            "duration_sec": round(time.time() - t0, 2),
            "stdout": out_chunk,
            "stderr": err_chunk,
            "stdout_total_chars": out_total,
            "stderr_total_chars": err_total,
            "stdout_truncated": out_trunc,
            "stderr_truncated": err_trunc,
            "pool_state": self.pool_state,
            "max_duration_reached": self.max_duration_reached,
        }

    def _resolve_token_for_repo(self, repo: str) -> str:
        if self.token_getter:
            try:
                tok = self.token_getter(repo)
                if tok:
                    return tok
            except Exception:
                pass
        return self.target_token

    def _evict_lru_workspaces_if_needed(self, *, keep_repo: str = "") -> list[str]:
        evicted: list[str] = []
        if self.min_free_disk_bytes <= 0:
            return evicted
        probe_dir = self.workspaces_root if os.path.isdir(self.workspaces_root) else os.path.dirname(self.home_workspace_dir)
        while True:
            try:
                free_bytes = shutil.disk_usage(probe_dir).free
            except OSError:
                break
            if free_bytes >= self.min_free_disk_bytes:
                break
            with self.lock:
                candidates = [
                    (1 if info.get("is_home") else 0, float(info.get("last_used") or 0.0), slug, info.get("path", ""))
                    for slug, info in self.repo_workspaces.items()
                    if slug != self.active_repo and slug != keep_repo
                ]
            if not candidates:
                break
            candidates.sort()
            _, _, victim_slug, victim_path = candidates[0]
            if victim_path and os.path.isdir(victim_path):
                shutil.rmtree(victim_path, ignore_errors=True)
            with self.lock:
                self.repo_workspaces.pop(victim_slug, None)
            evicted.append(victim_slug)
        return evicted

    def switch_repo(self, repo: str, *, ref: str = "", remote_url: str = "") -> dict:
        """Switch active workspace to another repository (preserving per-repo target/ caches with LRU eviction)."""
        slug = validate_repo_slug(repo)
        env = build_sanitized_env({"GIT_TERMINAL_PROMPT": "0"}, enforce_incremental=self.enforce_incremental)
        evicted: list[str] = []
        switched = False
        warm_hit = False

        with self.lock:
            existing = self.repo_workspaces.get(slug)
            same_active = slug == self.active_repo

        if same_active and existing and os.path.isdir(existing["path"]):
            with self.lock:
                existing["last_used"] = time.time()
            warm_hit = True
        elif existing and os.path.isdir(existing["path"]):
            with self.lock:
                existing["last_used"] = time.time()
                self.active_repo = slug
                self.target_repo = slug
                self.workspace_dir = existing["path"]
            switched = True
            warm_hit = True
            self._notify_metadata_change()
        else:
            evicted = self._evict_lru_workspaces_if_needed(keep_repo=slug)
            os.makedirs(self.workspaces_root, exist_ok=True)
            ws_path = os.path.join(self.workspaces_root, slug.replace("/", "__"))
            if os.path.exists(ws_path):
                shutil.rmtree(ws_path, ignore_errors=True)
            clone_url = (remote_url or f"https://github.com/{slug}.git").strip()
            tok = self._resolve_token_for_repo(slug)
            secrets_to_mask: list[str] = []
            argv = ["git"]
            if tok and clone_url.startswith("https://github.com/"):
                basic = base64.b64encode(f"x-access-token:{tok}".encode("utf-8")).decode("ascii")
                secrets_to_mask.extend([tok, basic])
                argv.extend(["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"])
            argv.extend(["clone", "--depth=1", clone_url, ws_path])
            proc = subprocess.run(
                argv,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=240,
            )
            if proc.returncode != 0 and secrets_to_mask:
                # Fallback to unauthenticated clone for public repositories when org-scoped token lacks access.
                shutil.rmtree(ws_path, ignore_errors=True)
                proc2 = subprocess.run(
                    ["git", "clone", "--depth=1", clone_url, ws_path],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=240,
                )
                if proc2.returncode == 0:
                    proc = proc2
            if proc.returncode != 0:
                shutil.rmtree(ws_path, ignore_errors=True)
                err_msg = redact_sensitive(proc.stderr or proc.stdout, secrets_to_mask=secrets_to_mask)
                raise RuntimeError(
                    f"Failed to clone {slug} for cross-org workspace switch: {err_msg.strip()}. "
                    f"Ensure the GitHub App is installed on {slug.split('/', 1)[0]} or TARGET_TOKEN has access."
                )
            with self.lock:
                self.repo_workspaces[slug] = {
                    "path": ws_path,
                    "last_used": time.time(),
                    "is_home": False,
                }
                self.active_repo = slug
                self.target_repo = slug
                self.workspace_dir = ws_path
            switched = True
            self._notify_metadata_change()

        head = ""
        if ref:
            self._git_fetch_ref(ref, env=env, remote=remote_url or "")
            co_proc = subprocess.run(
                ["git", "checkout", "--force", "FETCH_HEAD"],
                cwd=self.workspace_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            if co_proc.returncode != 0:
                raise RuntimeError(co_proc.stderr)
        submodules_updated = self._ensure_submodules_initialized(env=env, slug=slug)
        toolchain_prewarmed = self._prewarm_rust_toolchain(env=env)
        try:
            head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=self.workspace_dir, env=env, text=True
            ).strip()
        except Exception:
            pass
        return {
            "ok": True,
            "switched": switched,
            "warm_hit": warm_hit,
            "submodules_updated": submodules_updated,
            "toolchain_prewarmed": toolchain_prewarmed,
            "active_repo": self.active_repo,
            "workspace_dir": self.workspace_dir,
            "head": head,
            "warm_repos": sorted(self.repo_workspaces.keys()),
            "evicted": evicted,
        }

    def _prewarm_rust_toolchain(self, *, env: dict[str, str] | None = None) -> bool:
        """Best-effort pre-warm of rust-toolchain.toml / rust-toolchain after repo switch."""
        has_toolchain_file = any(
            os.path.isfile(os.path.join(self.workspace_dir, name))
            for name in ("rust-toolchain.toml", "rust-toolchain")
        )
        if not has_toolchain_file:
            return False
        rustup_bin = shutil.which("rustup")
        if not rustup_bin:
            return False
        try:
            proc = subprocess.run(
                [rustup_bin, "show", "active-toolchain"],
                cwd=self.workspace_dir,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=300,
                check=False,
            )
            return proc.returncode == 0
        except Exception:
            return False

    def _ensure_submodules_initialized(self, *, env: dict[str, str], slug: str) -> bool:
        """Initialize/update git submodules when .gitmodules is present in the active workspace."""
        gitmodules = os.path.join(self.workspace_dir, ".gitmodules")
        if not os.path.isfile(gitmodules):
            return False
        tok = self._resolve_token_for_repo(slug)
        argv = ["git"]
        if tok:
            basic = base64.b64encode(f"x-access-token:{tok}".encode("utf-8")).decode("ascii")
            argv.extend(["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"])
        argv.extend(["submodule", "update", "--init", "--recursive"])
        proc = subprocess.run(
            argv,
            cwd=self.workspace_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=240,
        )
        if proc.returncode != 0 and tok:
            # Fallback to unauthenticated submodule update for public submodules
            proc2 = subprocess.run(
                ["git", "submodule", "update", "--init", "--recursive"],
                cwd=self.workspace_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=240,
            )
            if proc2.returncode == 0:
                return True
            return False
        return proc.returncode == 0

    @staticmethod
    def _extract_submodule_updates_from_patch(patch_bytes: bytes) -> list[tuple[str, str]]:
        """Extract (submodule_path, target_sha) pairs from git diff Subproject commit hunks."""
        if b"Subproject commit " not in patch_bytes:
            return []
        text = patch_bytes.decode("utf-8", errors="replace")
        updates: list[tuple[str, str]] = []
        current_path = ""
        for line in text.splitlines():
            if line.startswith("diff --git a/"):
                parts = line.split(" b/", 1)
                current_path = parts[1].strip() if len(parts) == 2 else ""
            elif line.startswith("+Subproject commit ") and current_path:
                sha = line[len("+Subproject commit "):].strip()
                if sha.endswith("-dirty"):
                    sha = sha[:-len("-dirty")]
                if re.fullmatch(r"[0-9a-fA-F]{7,40}", sha):
                    updates.append((current_path, sha))
        return updates

    def _sync_submodules_after_delta(
        self,
        *,
        env: dict[str, str],
        patch_bytes: bytes,
        head_changed: bool,
        explicit_updates: list[dict] | None = None,
    ) -> list[str]:
        """Ensure submodule checkouts match HEAD and any Subproject commit updates in patch_bytes."""
        slug = self.active_repo or self.target_repo
        updated: list[str] = []
        if head_changed and self._ensure_submodules_initialized(env=env, slug=slug):
            updated.append("*")

        merged: dict[str, str] = {}
        for sub_rel, target_sha in self._extract_submodule_updates_from_patch(patch_bytes):
            merged[sub_rel] = target_sha
        if isinstance(explicit_updates, list):
            for item in explicit_updates:
                if not isinstance(item, dict):
                    continue
                sub_rel = str(item.get("path") or "").strip().replace("\\", "/")
                target_sha = str(item.get("sha") or "").strip()
                if sub_rel and re.fullmatch(r"[0-9a-fA-F]{7,40}", target_sha) and set(target_sha) != {"0"}:
                    merged[sub_rel] = target_sha
        sub_updates = list(merged.items())
        if not sub_updates:
            return updated

        tok = self._resolve_token_for_repo(slug) if slug else ""
        for sub_rel, target_sha in sub_updates:
            sub_dir = self._resolve_workspace_path(sub_rel)
            if not os.path.isdir(os.path.join(sub_dir, ".git")) and not os.path.isfile(os.path.join(sub_dir, ".git")):
                init_argv = ["git"]
                if tok:
                    basic = base64.b64encode(f"x-access-token:{tok}".encode("utf-8")).decode("ascii")
                    init_argv.extend(["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"])
                init_argv.extend(["submodule", "update", "--init", "--recursive", "--", sub_rel])
                init_proc = subprocess.run(
                    init_argv,
                    cwd=self.workspace_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=240,
                )
                if init_proc.returncode != 0 and tok:
                    subprocess.run(
                        ["git", "submodule", "update", "--init", "--recursive", "--", sub_rel],
                        cwd=self.workspace_dir,
                        env=env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=240,
                    )
            if not os.path.isdir(sub_dir):
                continue
            cur_proc = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=sub_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            if cur_proc.returncode == 0 and cur_proc.stdout.strip().lower() == target_sha.lower():
                continue
            cat_proc = subprocess.run(
                ["git", "cat-file", "-e", f"{target_sha}^{{commit}}"],
                cwd=sub_dir,
                env=env,
                capture_output=True,
                timeout=30,
            )
            if cat_proc.returncode != 0:
                fetch_argv = ["git"]
                if tok:
                    basic = base64.b64encode(f"x-access-token:{tok}".encode("utf-8")).decode("ascii")
                    fetch_argv.extend(["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"])
                fetch_argv.extend(["fetch", "--depth=1", "origin", target_sha])
                f_proc = subprocess.run(
                    fetch_argv,
                    cwd=sub_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=180,
                )
                if f_proc.returncode != 0:
                    # Fallback: unauthenticated or full ref fetch
                    subprocess.run(
                        ["git", "fetch", "origin"],
                        cwd=sub_dir,
                        env=env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=180,
                    )
            co_proc = subprocess.run(
                ["git", "checkout", "--force", target_sha],
                cwd=sub_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            if co_proc.returncode == 0:
                updated.append(f"{sub_rel}@{target_sha[:12]}")
        return updated

    def _git_fetch_ref(self, ref: str, *, env: dict[str, str], remote: str = "") -> None:
        if not re.fullmatch(r"[A-Za-z0-9._/@-]+", ref):
            raise ValueError(f"Unsafe ref characters: {ref!r}")
        active_repo = self.active_repo or self.target_repo
        tok = self._resolve_token_for_repo(active_repo) if active_repo else ""
        if active_repo and tok and not remote:
            basic = base64.b64encode(f"x-access-token:{tok}".encode("utf-8")).decode("ascii")
            remote_url = f"https://github.com/{active_repo}.git"
            fetch_proc = subprocess.run(
                [
                    "git",
                    "-c",
                    f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}",
                    "fetch",
                    "--depth=1",
                    remote_url,
                    ref,
                ],
                cwd=self.workspace_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            if fetch_proc.returncode != 0:
                fallback_proc = subprocess.run(
                    ["git", "fetch", "--depth=1", remote_url, ref],
                    cwd=self.workspace_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=120,
                )
                if fallback_proc.returncode == 0:
                    return
                raise RuntimeError(
                    redact_sensitive(fetch_proc.stderr, secrets_to_mask=[tok, basic])
                )
        else:
            src = remote or "origin"
            fetch_proc = subprocess.run(
                ["git", "fetch", src, ref],
                cwd=self.workspace_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            if fetch_proc.returncode != 0:
                raise RuntimeError(fetch_proc.stderr.strip() or f"git fetch {src} {ref} failed")

    def _git_porcelain(self, env: dict[str, str]) -> list[str]:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=self.workspace_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git status --porcelain failed: {proc.stderr.strip()}")
        return [line for line in proc.stdout.splitlines() if line.strip()]

    def run_sync(self, payload: dict) -> dict:
        """Unified sync primitive: git_ref | apply_patch | merge_main | status (with optional cross-repo switch)."""
        action = str(payload.get("action") or "git_ref").strip().lower()
        req_repo = str(payload.get("repo") or "").strip()
        if req_repo:
            self.switch_repo(req_repo, remote_url=str(payload.get("remote_url") or ""))
        env = build_sanitized_env({"GIT_TERMINAL_PROMPT": "0"}, enforce_incremental=self.enforce_incremental)

        if action == "status":
            porcelain = self._git_porcelain(env)
            head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=self.workspace_dir, env=env, text=True
            ).strip()
            branch = subprocess.check_output(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.workspace_dir, env=env, text=True
            ).strip()
            return {
                "ok": True,
                "action": "status",
                "head": head,
                "branch": branch,
                "clean": len(porcelain) == 0,
                "porcelain": porcelain,
            }

        if action == "git_ref":
            ref = str(payload.get("ref") or payload.get("sha") or "").strip()
            if not ref:
                raise ValueError("'ref' or 'sha' is required for sync git_ref.")
            self._git_fetch_ref(ref, env=env, remote=str(payload.get("remote") or ""))
            self._clean_workspace_preserve_target()
            co_proc = subprocess.run(
                ["git", "checkout", "--force", "FETCH_HEAD"],
                cwd=self.workspace_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            if co_proc.returncode != 0:
                raise RuntimeError(co_proc.stderr)
            head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=self.workspace_dir, env=env, text=True
            ).strip()
            return {"ok": True, "action": "git_ref", "head": head, "ref": ref, "active_repo": self.active_repo, "warm_repos": sorted(self.repo_workspaces.keys())}

        if action == "apply_patch":
            patch_bytes = self._decode_patch_payload(payload)
            if not patch_bytes.strip():
                raise ValueError("'patch', 'patch_b64', or 'patch_gz_b64' is required for apply_patch.")
            argv = ["git", "apply", "--binary", "--whitespace=nowarn"]
            if payload.get("check_only"):
                argv.append("--check")
            if payload.get("reverse"):
                argv.append("--reverse")
            if payload.get("three_way"):
                argv.append("--3way")
            proc = subprocess.run(
                argv,
                input=patch_bytes,
                cwd=self.workspace_dir,
                env=env,
                capture_output=True,
                timeout=60,
            )
            if proc.returncode != 0:
                stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"git apply failed: {stderr_text}")
            porcelain = self._git_porcelain(env)
            return {
                "ok": True,
                "action": "apply_patch",
                "check_only": bool(payload.get("check_only")),
                "patch_bytes": len(patch_bytes),
                "porcelain": porcelain,
            }

        if action == "workspace_delta":
            t0 = time.monotonic()
            base_sha = str(payload.get("base_sha") or "").strip()
            head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=self.workspace_dir, env=env, text=True
            ).strip()
            fetched_base = False
            head_changed = False
            if base_sha and head != base_sha:
                head_changed = True
                if not re.fullmatch(r"[A-Za-z0-9._/@-]+", base_sha):
                    raise ValueError(f"Unsafe base_sha: {base_sha!r}")
                cat_proc = subprocess.run(
                    ["git", "cat-file", "-e", f"{base_sha}^{{commit}}"],
                    cwd=self.workspace_dir,
                    env=env,
                    capture_output=True,
                    timeout=30,
                )
                if cat_proc.returncode == 0:
                    co_target = base_sha
                else:
                    self._git_fetch_ref(base_sha, env=env, remote=str(payload.get("remote") or ""))
                    co_target = "FETCH_HEAD"
                    fetched_base = True
                co_proc = subprocess.run(
                    ["git", "checkout", "--force", co_target],
                    cwd=self.workspace_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                )
                if co_proc.returncode != 0:
                    raise RuntimeError(f"git checkout base_sha failed: {co_proc.stderr.strip()}")
                head = subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=self.workspace_dir, env=env, text=True
                ).strip()

            clean_first = bool(payload.get("clean_first", True))
            if clean_first:
                # Only revert tracked files that actually differ from HEAD so unchanged files
                # keep their exact mtimes and Cargo incremental fingerprints stay 100% hot.
                diff_names = subprocess.run(
                    ["git", "diff", "--name-only", "-z", "HEAD"],
                    cwd=self.workspace_dir,
                    env=env,
                    capture_output=True,
                    timeout=30,
                )
                if diff_names.returncode == 0 and diff_names.stdout:
                    dirty_tracked = [
                        x.decode("utf-8", errors="surrogateescape")
                        for x in diff_names.stdout.split(b"\x00")
                        if x
                    ]
                    if dirty_tracked:
                        # Unstage any staged changes first (index only, does not touch working tree mtimes).
                        subprocess.run(
                            ["git", "reset", "-q", "HEAD", "--", *dirty_tracked],
                            cwd=self.workspace_dir,
                            env=env,
                            capture_output=True,
                            timeout=60,
                        )
                        co_dirty = subprocess.run(
                            ["git", "checkout", "HEAD", "--", *dirty_tracked],
                            cwd=self.workspace_dir,
                            env=env,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=60,
                        )
                        if co_dirty.returncode != 0:
                            raise RuntimeError(f"git checkout dirty files failed: {co_dirty.stderr.strip()}")
                clean_proc = subprocess.run(
                    ["git", "clean", "-fd", "-e", "target"],
                    cwd=self.workspace_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                )
                if clean_proc.returncode != 0:
                    raise RuntimeError(f"git clean failed: {clean_proc.stderr.strip()}")

            patch_bytes = self._decode_patch_payload(payload)
            if patch_bytes.strip():
                apply_proc = subprocess.run(
                    ["git", "apply", "--binary", "--whitespace=nowarn"],
                    input=patch_bytes,
                    cwd=self.workspace_dir,
                    env=env,
                    capture_output=True,
                    timeout=60,
                )
                if apply_proc.returncode != 0:
                    stderr_text = apply_proc.stderr.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"git apply failed: {stderr_text}")

            untracked_files: list[str] = []
            if payload.get("untracked_tar_gz_b64"):
                untracked_files = self._extract_untracked_tar_gz(str(payload["untracked_tar_gz_b64"]))

            submodules_synced = self._sync_submodules_after_delta(
                env=env,
                patch_bytes=patch_bytes,
                head_changed=head_changed,
                explicit_updates=payload.get("submodule_updates"),
            )
            porcelain = self._git_porcelain(env)
            return {
                "ok": True,
                "action": "workspace_delta",
                "head": head,
                "fetched_base": fetched_base,
                "submodules_synced": submodules_synced,
                "patch_bytes": len(patch_bytes),
                "untracked_count": len(untracked_files),
                "untracked_files": untracked_files[:50],
                "active_repo": self.active_repo,
                "dirty_files": porcelain[:100],
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }

        if action == "merge_main":
            porcelain = self._git_porcelain(env)
            if porcelain:
                raise ValueError(
                    "Working tree is not clean; commit or clean changes before merge_main. "
                    f"Dirty files: {porcelain[:10]}"
                )
            base_ref = str(payload.get("base_ref") or payload.get("ref") or "main").strip()
            if not re.fullmatch(r"[A-Za-z0-9._/@-]+", base_ref):
                raise ValueError(f"Unsafe base_ref: {base_ref!r}")
            fetch_remote = bool(payload.get("fetch", True))
            if fetch_remote:
                self._git_fetch_ref(base_ref, env=env, remote=str(payload.get("remote") or ""))
                merge_target = "FETCH_HEAD"
            else:
                merge_target = base_ref
            merge_proc = subprocess.run(
                ["git", "merge", "--no-edit", merge_target],
                cwd=self.workspace_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            if merge_proc.returncode != 0:
                subprocess.run(["git", "merge", "--abort"], cwd=self.workspace_dir, env=env, capture_output=True)
                return {
                    "ok": False,
                    "action": "merge_main",
                    "conflict": True,
                    "base_ref": base_ref,
                    "stdout": merge_proc.stdout.strip(),
                    "stderr": merge_proc.stderr.strip(),
                }
            head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=self.workspace_dir, env=env, text=True
            ).strip()
            post_porcelain = self._git_porcelain(env)
            return {
                "ok": True,
                "action": "merge_main",
                "base_ref": base_ref,
                "head": head,
                "clean": len(post_porcelain) == 0,
                "porcelain": post_porcelain,
            }

        raise ValueError(f"Unknown sync action: {action!r}")

    @staticmethod
    def _decode_patch_payload(payload: dict) -> bytes:
        if payload.get("patch_gz_b64"):
            compressed = base64.b64decode(str(payload["patch_gz_b64"]))
            raw = gzip.decompress(compressed)
        elif payload.get("patch_b64"):
            raw = base64.b64decode(str(payload["patch_b64"]))
        else:
            raw = str(payload.get("patch") or "").encode("utf-8")
        if len(raw) > MAX_DELTA_PATCH_BYTES:
            raise ValueError(f"Decoded patch exceeds {MAX_DELTA_PATCH_BYTES} bytes limit (got {len(raw)})")
        return raw

    def _extract_untracked_tar_gz(self, tar_gz_b64: str) -> list[str]:
        raw = base64.b64decode(tar_gz_b64)
        extracted: list[str] = []
        total_bytes = 0
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
            for member in tf.getmembers():
                if not (member.isfile() or member.isdir()):
                    raise ValueError(f"Unsupported tar member type for untracked sync: {member.name!r}")
                raw_rel = member.name.replace("\\", "/")
                if raw_rel.startswith("/") or ".." in raw_rel.split("/"):
                    raise ValueError(f"Unsafe path in untracked archive: {member.name!r}")
                rel = raw_rel
                while rel.startswith("./"):
                    rel = rel[2:]
                if not rel or rel == ".":
                    continue
                top = rel.split("/", 1)[0]
                if top in (".git", "target"):
                    raise ValueError(f"Refusing to write protected path in untracked archive: {rel!r}")
                dest = self._resolve_workspace_path(rel)
                if member.isdir():
                    os.makedirs(dest, exist_ok=True)
                    continue
                if len(extracted) >= MAX_DELTA_UNTRACKED_FILES:
                    raise ValueError(f"Untracked file count exceeds limit ({MAX_DELTA_UNTRACKED_FILES})")
                if member.size < 0 or (total_bytes + member.size) > MAX_DELTA_UNTRACKED_BYTES:
                    raise ValueError(
                        f"Untracked files total size exceeds {MAX_DELTA_UNTRACKED_BYTES} bytes limit"
                    )
                fobj = tf.extractfile(member)
                if fobj is None:
                    continue
                data = fobj.read()
                total_bytes += len(data)
                if total_bytes > MAX_DELTA_UNTRACKED_BYTES:
                    raise ValueError(
                        f"Untracked files total size exceeds {MAX_DELTA_UNTRACKED_BYTES} bytes limit"
                    )
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "wb") as out_fh:
                    out_fh.write(data)
                if os.name != "nt" and (member.mode & 0o111):
                    try:
                        os.chmod(dest, 0o755)
                    except OSError:
                        pass
                extracted.append(rel)
        return extracted

    def _lease_metadata_snapshot(self) -> dict:
        now = time.time()
        with self.lock:
            lease_owner = self.lease_owner
            lease_expires_at = self.lease_expires_at
        remaining = max(0, int(lease_expires_at - now)) if lease_expires_at > 0 else 0
        return {
            "lease_owner": lease_owner,
            "lease_expires_at": lease_expires_at,
            "lease_remaining_sec": remaining,
        }

    def _heartbeat_lease_on_exec(self, payload: dict | None = None) -> bool:
        """Extend active lease expiration on sync-exec when caller matches the active lease."""
        p = payload if isinstance(payload, dict) else {}
        req_owner = str(p.get("lease_owner") or p.get("owner") or "").strip()
        req_lease_id = str(p.get("lease_id") or "").strip()
        req_ttl = p.get("lease_ttl_sec")
        extended = False
        now = time.time()
        with self.lock:
            if (
                self.pool_state != "leased"
                or not self.lease_owner
                or self.max_duration_reached
            ):
                return False
            if req_owner and req_owner != self.lease_owner:
                return False
            if req_lease_id and req_lease_id != self.lease_id:
                return False
            base_ttl = int(req_ttl) if req_ttl else int(self.lease_ttl_sec or DEFAULT_LEASE_TTL_SEC)
            ttl_sec = min(max(base_ttl, 5), 21600)
            new_expires_at = int(now + ttl_sec)
            self.last_activity_at = now
            if new_expires_at > self.lease_expires_at:
                self.lease_expires_at = new_expires_at
                extended = True
        if extended:
            self._notify_metadata_change()
        return extended

    def run_sync_exec(self, payload: dict) -> dict:
        """Fused single-round-trip workspace sync followed immediately by command execution."""
        t0 = time.monotonic()
        sync_payload = payload.get("sync") if isinstance(payload.get("sync"), dict) else None
        exec_payload = payload.get("exec") if isinstance(payload.get("exec"), dict) else None
        if exec_payload is None and payload.get("cmd"):
            exec_payload = {
                k: payload[k]
                for k in ("cmd", "timeout_sec", "cwd", "max_bytes", "offset", "env")
                if k in payload
            }
        if not exec_payload or not str(exec_payload.get("cmd") or "").strip():
            raise ValueError("'exec.cmd' is required for sync-exec.")

        sync_res: dict | None = None
        if sync_payload:
            try:
                sync_res = self.run_sync(sync_payload)
            except Exception as exc:
                self._heartbeat_lease_on_exec(payload)
                return {
                    "ok": False,
                    "stage": "sync",
                    "error": str(exc),
                    "sync": None,
                    "exec": None,
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    **self._lease_metadata_snapshot(),
                }
            if not sync_res.get("ok"):
                self._heartbeat_lease_on_exec(payload)
                return {
                    "ok": False,
                    "stage": "sync",
                    "error": str(sync_res.get("error") or "sync returned ok=False"),
                    "sync": sync_res,
                    "exec": None,
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    **self._lease_metadata_snapshot(),
                }

        lock_path = os.path.join(self.workspace_dir, "Cargo.lock")
        pre_lock_bytes = _read_file_bytes(lock_path)
        pre_lock_sha = hashlib.sha256(pre_lock_bytes).hexdigest() if pre_lock_bytes is not None else None
        exec_res = self.run_exec(exec_payload)
        post_lock_bytes = _read_file_bytes(lock_path)
        post_lock_sha = hashlib.sha256(post_lock_bytes).hexdigest() if post_lock_bytes is not None else None
        cargo_lock_drifted = bool(pre_lock_sha is not None and post_lock_sha != pre_lock_sha)
        cargo_lock_diff_gz_b64 = (
            _build_cargo_lock_diff_gz_b64(pre_lock_bytes, post_lock_bytes)
            if cargo_lock_drifted
            else None
        )
        self._heartbeat_lease_on_exec(payload)
        exec_meta = {k: v for k, v in exec_res.items() if k not in ("stdout", "stderr")}
        result = {
            "ok": bool(exec_res.get("ok")),
            "stage": "exec",
            "sync": sync_res,
            "exec": exec_meta,
            "exit_code": exec_res.get("exit_code"),
            "stdout": exec_res.get("stdout", ""),
            "stderr": exec_res.get("stderr", ""),
            "exec_id": exec_res.get("exec_id", ""),
            "cargo_lock_drifted": cargo_lock_drifted,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            **self._lease_metadata_snapshot(),
        }
        if cargo_lock_diff_gz_b64:
            result["cargo_lock_diff_gz_b64"] = cargo_lock_diff_gz_b64
        return result

    def run_git_sync(self, payload: dict) -> dict:
        """Backward-compatible wrapper for /git-sync."""
        p = dict(payload)
        p.setdefault("action", "git_ref")
        return self.run_sync(p)

    def run_fs(self, payload: dict) -> dict:
        """Workspace-confined single-file read/write/list/delete/artifact primitive."""
        action = str(payload.get("action") or "read").strip().lower()
        rel_path = str(payload.get("path") or "").strip()

        if action == "list":
            target = self._resolve_workspace_path(rel_path) if rel_path else self.workspace_dir
            if not os.path.isdir(target):
                raise FileNotFoundError(f"Directory not found: {rel_path or '.'}")
            entries = []
            for name in sorted(os.listdir(target))[:500]:
                full = os.path.join(target, name)
                st = os.lstat(full)
                entries.append(
                    {
                        "name": name,
                        "is_dir": os.path.isdir(full),
                        "size": st.st_size,
                    }
                )
            return {"ok": True, "action": "list", "path": rel_path or ".", "entries": entries}

        if not rel_path:
            raise ValueError("'path' is required for fs operation.")
        target = self._resolve_workspace_path(rel_path)

        if action == "read":
            if not os.path.isfile(target):
                raise FileNotFoundError(f"File not found: {rel_path}")
            encoding = str(payload.get("encoding") or "utf-8").strip().lower()
            offset = max(0, int(payload.get("offset") or 0))
            max_bytes = min(max(int(payload.get("max_bytes") or MAX_FS_READ_BYTES), 1), MAX_FS_READ_BYTES)
            size = os.path.getsize(target)
            with open(target, "rb") as fh:
                fh.seek(offset)
                raw = fh.read(max_bytes)
            truncated = (offset + len(raw)) < size
            if encoding == "base64":
                return {
                    "ok": True,
                    "action": "read",
                    "path": rel_path,
                    "size": size,
                    "offset": offset,
                    "truncated": truncated,
                    "content_b64": base64.b64encode(raw).decode("ascii"),
                }
            return {
                "ok": True,
                "action": "read",
                "path": rel_path,
                "size": size,
                "offset": offset,
                "truncated": truncated,
                "content": raw.decode("utf-8", errors="replace"),
            }

        if action == "write":
            mkdirs = bool(payload.get("mkdirs", True))
            if mkdirs:
                os.makedirs(os.path.dirname(target), exist_ok=True)
            if "content_b64" in payload and payload["content_b64"] is not None:
                raw = base64.b64decode(str(payload["content_b64"]))
            elif "content" in payload and payload["content"] is not None:
                raw = str(payload["content"]).encode("utf-8")
            else:
                raise ValueError("'content' or 'content_b64' is required for fs write.")
            with open(target, "wb") as fh:
                fh.write(raw)
            return {"ok": True, "action": "write", "path": rel_path, "bytes_written": len(raw)}

        if action == "delete":
            norm_parts = os.path.normpath(rel_path).split(os.sep)
            if norm_parts and norm_parts[0] in (".git", "target"):
                raise ValueError(f"Refusing to delete protected path: {rel_path!r}")
            if not os.path.isfile(target):
                raise FileNotFoundError(f"File not found: {rel_path}")
            os.remove(target)
            return {"ok": True, "action": "delete", "path": rel_path}

        if action == "artifact":
            if not os.path.isfile(target):
                raise FileNotFoundError(f"Artifact not found: {rel_path}")
            size = os.path.getsize(target)
            if size > MAX_FS_ARTIFACT_BYTES:
                raise ValueError(f"Artifact exceeds {MAX_FS_ARTIFACT_BYTES} bytes limit (got {size})")
            with open(target, "rb") as fh:
                raw = fh.read()
            mime, _ = mimetypes.guess_type(target)
            return {
                "ok": True,
                "action": "artifact",
                "path": rel_path,
                "size": size,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "mime_type": mime or "application/octet-stream",
                "content_b64": base64.b64encode(raw).decode("ascii"),
            }

        raise ValueError(f"Unknown fs action: {action!r}")

    def sensitive_secrets(self) -> list[str]:
        """Return all active secret values (tokens, tunnel URL, OTKs, VNC cookies/password) for log redaction."""
        with self.lock:
            vals = [
                self.bearer_token,
                self.target_token,
                self.tunnel_url,
                self.vnc_password,
                *list(self.vnc_otks.keys()),
                *list(self.vnc_sessions.keys()),
            ]
        return [v for v in vals if v]

    def redact(self, text: str) -> str:
        return redact_sensitive(text, secrets_to_mask=self.sensitive_secrets())

    def record_input_event(self, payload: dict) -> dict:
        ev = {
            "ts_ms": int(time.time() * 1000),
            "action": str(payload.get("action") or "").strip().lower(),
            "x": int(payload["x"]) if payload.get("x") is not None else 0,
            "y": int(payload["y"]) if payload.get("y") is not None else 0,
            "to_x": int(payload["to_x"]) if payload.get("to_x") is not None else None,
            "to_y": int(payload["to_y"]) if payload.get("to_y") is not None else None,
            "delta": int(payload["delta"]) if payload.get("delta") is not None else None,
        }
        with self.lock:
            self.input_history.append(ev)
        return ev

    def get_input_history(self, *, clear: bool = False) -> list[dict]:
        with self.lock:
            items = list(self.input_history)
            if clear:
                self.input_history.clear()
        return items

    # -------------------------------------------------------------------
    # Screen recording (ffmpeg x11grab / gdigrab) & 16 MiB streaming download
    # -------------------------------------------------------------------

    def record_start(self, payload: dict) -> dict:
        if not self.enable_desktop:
            raise ValueError("Desktop is disabled on this worker (enable_desktop=false).")
        with self.lock:
            if self.active_rec_id:
                active = self.recordings.get(self.active_rec_id)
                if active and active.get("proc") and active["proc"].poll() is None:
                    if not payload.get("replace"):
                        raise ValueError(
                            f"A recording is already in progress ({self.active_rec_id}). Stop it first or pass replace=true."
                        )
        if payload.get("replace"):
            self.stop_active_recording()

        ffmpeg_bin = find_ffmpeg_binary(self.cache_dir)
        mode = str(payload.get("mode") or ("display2" if self.os_mode == "windows" else "desktop")).strip().lower()
        fps = int(payload.get("fps") or DEFAULT_RECORD_FPS)
        max_sec = int(payload.get("max_sec") or DEFAULT_RECORD_MAX_SEC)
        scale = int(payload["scale"]) if payload.get("scale") is not None else None
        crf = int(payload.get("crf") or 26)
        draw_mouse = bool(payload.get("draw_mouse", True))

        screens = []
        try:
            screens = desktop_list_screens()
        except Exception:
            screens = []
        region = resolve_capture_region(
            mode,
            os_mode=self.os_mode,
            screens=screens,
            x=payload.get("x"),
            y=payload.get("y"),
            w=payload.get("w"),
            h=payload.get("h"),
        )

        rec_id = f"rec-{int(time.time())}-{secrets.token_hex(4)}"
        mp4_path = os.path.join(self.record_dir, f"{rec_id}.mp4")
        stderr_path = os.path.join(self.record_dir, f"{rec_id}.stderr.log")
        argv = build_ffmpeg_record_cmd(
            ffmpeg_bin,
            mp4_path,
            os_mode=self.os_mode,
            region=region,
            fps=fps,
            max_sec=max_sec,
            scale=scale,
            crf=crf,
            draw_mouse=draw_mouse,
        )

        if bool(payload.get("clear_input_history", True)):
            self.get_input_history(clear=True)

        err_fh = open(stderr_path, "wb")
        popen_kwargs: dict = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.DEVNULL,
            "stderr": err_fh,
            "env": build_sanitized_env(enforce_incremental=self.enforce_incremental),
        }
        if sys.platform != "win32":
            popen_kwargs["preexec_fn"] = os.setsid
        else:
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

        try:
            proc = subprocess.Popen(argv, **popen_kwargs)
        except Exception:
            err_fh.close()
            raise

        started_at = time.time()
        rec_entry = {
            "rec_id": rec_id,
            "proc": proc,
            "err_fh": err_fh,
            "stderr_path": stderr_path,
            "mp4_path": mp4_path,
            "output_path": mp4_path,
            "format": "mp4",
            "mode": mode,
            "fps": fps,
            "max_sec": max_sec,
            "region": region,
            "started_at": started_at,
            "started_at_ms": int(started_at * 1000),
            "stopped_at": 0.0,
            "status": "recording",
            "size_bytes": 0,
            "sha256": "",
            "events_path": os.path.join(self.record_dir, f"{rec_id}.events.json"),
        }
        with self.lock:
            self.recordings[rec_id] = rec_entry
            self.active_rec_id = rec_id
        return {
            "ok": True,
            "rec_id": rec_id,
            "os": self.os_mode,
            "mode": mode,
            "fps": min(max(fps, 5), 30),
            "max_sec": min(max(max_sec, 1), 30),
            "region": region,
            "pid": proc.pid,
        }

    def stop_active_recording(self) -> None:
        with self.lock:
            rec_id = self.active_rec_id
            rec = self.recordings.get(rec_id) if rec_id else None
        if not rec:
            return
        proc = rec.get("proc")
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _terminate_process_tree(proc)
        err_fh = rec.get("err_fh")
        if err_fh:
            try:
                err_fh.close()
            except Exception:
                pass
            rec["err_fh"] = None
        with self.lock:
            if self.active_rec_id == rec_id:
                self.active_rec_id = ""
            rec["status"] = "stopped"

    def record_stop(self, payload: dict) -> dict:
        rec_id = str(payload.get("rec_id") or "").strip()
        with self.lock:
            if not rec_id:
                rec_id = self.active_rec_id
            rec = self.recordings.get(rec_id)
        if not rec:
            raise KeyError(f"Recording not found: {rec_id!r}")

        proc = rec.get("proc")
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                _terminate_process_tree(proc)
        err_fh = rec.get("err_fh")
        if err_fh:
            try:
                err_fh.close()
            except Exception:
                pass
            rec["err_fh"] = None

        stopped_at = time.time()
        with self.lock:
            if self.active_rec_id == rec_id:
                self.active_rec_id = ""

        mp4_path = rec["mp4_path"]
        if not os.path.isfile(mp4_path) or os.path.getsize(mp4_path) == 0:
            err_tail = ""
            try:
                with open(rec["stderr_path"], "r", encoding="utf-8", errors="replace") as fh:
                    err_tail = fh.read()[-1024:]
            except Exception:
                pass
            raise RuntimeError(f"Recording produced no video file ({rec_id}). ffmpeg stderr: {self.redact(err_tail)}")

        fmt = str(payload.get("format") or "mp4").strip().lower()
        if fmt not in RECORD_CONTENT_TYPES:
            raise ValueError(f"Unsupported recording format: {fmt!r} (expected mp4, webp, or gif)")

        out_path = mp4_path
        if fmt in ("webp", "gif"):
            ffmpeg_bin = find_ffmpeg_binary(self.cache_dir)
            out_path = os.path.join(self.record_dir, f"{rec_id}.{fmt}")
            transcode_fps = int(payload.get("transcode_fps") or 10)
            transcode_scale = int(payload["scale"]) if payload.get("scale") is not None else None
            t_argv = build_ffmpeg_transcode_cmd(
                ffmpeg_bin, mp4_path, out_path, fmt=fmt, fps=transcode_fps, scale=transcode_scale
            )
            res_t = subprocess.run(
                t_argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                env=build_sanitized_env(enforce_incremental=self.enforce_incremental),
            )
            if res_t.returncode != 0 or not os.path.isfile(out_path):
                raise RuntimeError(f"Transcode to {fmt} failed: {self.redact(res_t.stderr[-800:])}")

        size_bytes = os.path.getsize(out_path)
        h = hashlib.sha256()
        with open(out_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(STREAM_CHUNK_BYTES), b""):
                h.update(chunk)
        sha256 = h.hexdigest()

        start_ms = rec["started_at_ms"]
        stop_ms = int(stopped_at * 1000)
        events = []
        for ev in self.get_input_history(clear=False):
            if start_ms <= ev.get("ts_ms", 0) <= stop_ms:
                ev_copy = dict(ev)
                ev_copy["rel_ms"] = ev["ts_ms"] - start_ms
                events.append(ev_copy)
        try:
            with open(rec["events_path"], "w", encoding="utf-8") as efh:
                json.dump(events, efh, ensure_ascii=False, indent=2)
        except Exception:
            pass

        duration_sec = round(max(0.0, stopped_at - rec["started_at"]), 2)
        with self.lock:
            rec["output_path"] = out_path
            rec["format"] = fmt
            rec["stopped_at"] = stopped_at
            rec["status"] = "ready"
            rec["size_bytes"] = size_bytes
            rec["sha256"] = sha256

        return {
            "ok": True,
            "rec_id": rec_id,
            "format": fmt,
            "content_type": RECORD_CONTENT_TYPES[fmt],
            "size_bytes": size_bytes,
            "sha256": sha256,
            "duration_sec": duration_sec,
            "within_10mib_target": size_bytes <= MAX_RECORD_SIZE_BYTES,
            "downloadable": size_bytes <= MAX_RECORD_DOWNLOAD_BYTES,
            "max_download_bytes": MAX_RECORD_DOWNLOAD_BYTES,
            "download_path": f"/record/download?rec_id={rec_id}",
            "events_count": len(events),
            "events": events,
        }

    def get_record_download(self, rec_id: str) -> tuple[str, str, int, str, str]:
        """Return (file_path, content_type, size_bytes, sha256, filename) enforcing 16 MiB cap."""
        key = (rec_id or "").strip()
        if not key:
            raise ValueError("'rec_id' is required.")
        with self.lock:
            rec = self.recordings.get(key)
        if not rec:
            raise KeyError(f"Recording not found: {key!r}")
        out_path = str(rec.get("output_path") or "")
        if not out_path or not os.path.isfile(out_path):
            raise FileNotFoundError(f"Recording file not found for {key!r}")
        size_bytes = os.path.getsize(out_path)
        if size_bytes > MAX_RECORD_DOWNLOAD_BYTES:
            raise ValueError(
                f"Recording size {size_bytes} bytes exceeds streaming download limit "
                f"({MAX_RECORD_DOWNLOAD_BYTES} bytes / 16 MiB). Retry with shorter max_sec or scale=1280."
            )
        fmt = str(rec.get("format") or "mp4")
        ct = RECORD_CONTENT_TYPES.get(fmt, "application/octet-stream")
        return out_path, ct, size_bytes, str(rec.get("sha256") or ""), os.path.basename(out_path)

    # -------------------------------------------------------------------
    # On-demand Web VNC (noVNC + x11vnc/TightVNC) with OTK -> HttpOnly Cookie
    # -------------------------------------------------------------------

    def _has_active_vnc_activity_locked(self, now: float) -> bool:
        if not self.vnc_running:
            return False
        if len(self.vnc_ws_connections) == 0:
            return False
        return (now - self.vnc_last_activity_at) < self.vnc_idle_timeout_sec

    def has_active_vnc_activity(self, now: float | None = None) -> bool:
        t = time.time() if now is None else now
        with self.lock:
            return self._has_active_vnc_activity_locked(t)

    def record_vnc_activity(self) -> None:
        now = time.time()
        with self.lock:
            self.vnc_last_activity_at = now
            self.last_activity_at = now

    def register_vnc_ws(self, sock, stop_event: threading.Event) -> None:
        now = time.time()
        with self.lock:
            self.vnc_ws_connections.add((sock, stop_event))
            self.vnc_last_activity_at = now
            self.last_activity_at = now

    def unregister_vnc_ws(self, sock, stop_event: threading.Event) -> None:
        with self.lock:
            self.vnc_ws_connections.discard((sock, stop_event))

    def _start_vnc_backend(self, *, display: str = "") -> subprocess.Popen:
        """Start local loopback-only VNC server (x11vnc on Linux, TightVNC app-mode on Windows)."""
        rfb_password = secrets.token_hex(4)
        if self.os_mode == "windows" or sys.platform == "win32":
            tvn = find_tvnserver_binary(self.cache_dir)
            if not tvn:
                raise FileNotFoundError(
                    "TightVNC tvnserver.exe not found. Ensure setup_win_desktop.ps1 provisioned TightVNC."
                )
            ps_cfg = (
                '$ErrorActionPreference = "Stop"\n'
                '$key = "HKCU:\\Software\\TightVNC\\Server"\n'
                'if (-not (Test-Path $key)) { New-Item -Path $key -Force | Out-Null }\n'
                'Set-ItemProperty -Path $key -Name "LoopbackOnly" -Value 1 -Type DWord\n'
                f'Set-ItemProperty -Path $key -Name "RfbPort" -Value {int(self.vnc_port)} -Type DWord\n'
                'Set-ItemProperty -Path $key -Name "UseVncAuthentication" -Value 0 -Type DWord\n'
            )
            rc, _, err = _run_pwsh(ps_cfg, timeout=15)
            if rc != 0:
                raise RuntimeError(f"Failed to configure TightVNC loopback registry: {self.redact(err.strip())}")
            proc = subprocess.Popen(
                [tvn, "-run"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=build_sanitized_env(enforce_incremental=self.enforce_incremental),
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
            )
            time.sleep(1.0)
            share_cmd = build_tightvnc_share_cmd(tvn, display=display or "display2")
            subprocess.run(share_cmd, capture_output=True, timeout=10, env=build_sanitized_env())
            with self.lock:
                self.vnc_password = ""
            return proc

        x11vnc_bin = shutil.which("x11vnc")
        if not x11vnc_bin:
            raise FileNotFoundError("x11vnc not found. Ensure setup_linux_desktop.sh installed x11vnc.")
        fd, pw_path = tempfile.mkstemp(prefix="ci_vnc_pw_", dir=self.log_dir)
        os.chmod(pw_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rfb_password + "\n")
        disp = os.environ.get("DISPLAY") or ":99"
        argv = build_x11vnc_cmd(
            display=disp,
            rfb_port=self.vnc_port,
            passwd_file=pw_path,
            x11vnc_bin=x11vnc_bin,
        )
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=build_sanitized_env(enforce_incremental=self.enforce_incremental),
            preexec_fn=os.setsid if sys.platform != "win32" else None,
        )
        with self.lock:
            self.vnc_passwd_file = pw_path
            self.vnc_password = rfb_password
        return proc

    def vnc_start(self, payload: dict) -> dict:
        if not self.enable_desktop:
            raise ValueError("Desktop is disabled on this worker (enable_desktop=false).")

        tunnel_url = self.tunnel_url
        if not tunnel_url and self.ensure_tunnel_fn is not None:
            try:
                tunnel_url = (self.ensure_tunnel_fn() or "").rstrip("/")
                if tunnel_url:
                    with self.lock:
                        self.tunnel_url = tunnel_url
            except Exception as exc:
                raise RuntimeError(
                    "Web VNC requires a direct cloudflared tunnel and cannot run over github-relay "
                    f"(on-demand tunnel startup failed: {self.redact(str(exc))}). "
                    "Use 'screenshot' or 'record' as fallback."
                ) from exc
        if not tunnel_url:
            raise RuntimeError(
                "Web VNC requires an active cloudflared tunnel and cannot run over github-relay. "
                "Use 'screenshot' or 'record' as fallback."
            )

        owner = str(payload.get("owner") or "").strip()
        lease_ttl_sec = min(max(int(payload.get("lease_ttl_sec") or DEFAULT_VNC_LEASE_TTL_SEC), 30), 21600)
        vnc_idle_sec = min(max(int(payload.get("vnc_idle_timeout_sec") or DEFAULT_VNC_IDLE_TIMEOUT_SEC), 5), 7200)
        otk_ttl_sec = min(max(int(payload.get("otk_ttl_sec") or DEFAULT_VNC_OTK_TTL_SEC), 10), 600)
        display = str(payload.get("display") or ("display2" if self.os_mode == "windows" else "desktop")).strip()

        if owner:
            self.pool_acquire({"owner": owner, "lease_ttl_sec": lease_ttl_sec})
        else:
            with self.lock:
                if self.pool_state == "draining" or self.max_duration_reached:
                    raise PoolConflictError("Worker is draining due to max_duration_reached.", {"pool_state": "draining"})

        need_start = False
        with self.lock:
            if not self.vnc_running or (self.vnc_proc is not None and self.vnc_proc.poll() is not None):
                need_start = True
        if need_start:
            proc = self._start_vnc_backend(display=display)
            now = time.time()
            with self.lock:
                self.vnc_proc = proc
                self.vnc_running = True
                self.vnc_started_at = now
                self.vnc_last_activity_at = now

        now = time.time()
        otk = secrets.token_urlsafe(32)
        otk_expires_at = now + otk_ttl_sec
        with self.lock:
            self.vnc_idle_timeout_sec = vnc_idle_sec
            self.vnc_lease_id = self.lease_id
            self.vnc_owner = self.lease_owner
            self.vnc_last_activity_at = now
            self.last_activity_at = now
            self.vnc_otks = {k: v for k, v in self.vnc_otks.items() if v.get("expires_at", 0) > now}
            self.vnc_otks[otk] = {
                "expires_at": otk_expires_at,
                "lease_id": self.lease_id,
                "owner": self.lease_owner,
            }
            lease_id = self.lease_id
            lease_owner = self.lease_owner
            lease_expires_at = self.lease_expires_at

        return {
            "ok": True,
            "login_url": f"{tunnel_url}/vnc/login?otk={otk}",
            "otk_expires_at": int(otk_expires_at),
            "otk_ttl_sec": otk_ttl_sec,
            "lease_id": lease_id,
            "lease_owner": lease_owner,
            "lease_expires_at": lease_expires_at,
            "vnc_idle_timeout_sec": vnc_idle_sec,
            "vnc_port": self.vnc_port,
            "display": display,
        }

    def vnc_consume_otk(self, otk: str) -> str | None:
        """Validate and immediately burn a 256-bit OTK, returning a 256-bit HttpOnly session token."""
        candidate = (otk or "").strip()
        if not candidate:
            return None
        now = time.time()
        with self.lock:
            if not self.vnc_running:
                return None
            matched_key = None
            for k in list(self.vnc_otks.keys()):
                if hmac.compare_digest(k, candidate):
                    matched_key = k
                    break
            if matched_key is None:
                return None
            meta = self.vnc_otks.pop(matched_key)
            if meta.get("expires_at", 0) <= now:
                return None
            session_token = secrets.token_urlsafe(32)
            self.vnc_sessions[session_token] = {
                "expires_at": now + DEFAULT_VNC_COOKIE_TTL_SEC,
                "lease_id": meta.get("lease_id", ""),
                "created_at": now,
            }
            self.vnc_last_activity_at = now
            self.last_activity_at = now
            return session_token

    def vnc_validate_session(self, session_token: str) -> bool:
        candidate = (session_token or "").strip()
        if not candidate:
            return False
        now = time.time()
        with self.lock:
            if not self.vnc_running:
                return False
            for k, meta in list(self.vnc_sessions.items()):
                if meta.get("expires_at", 0) <= now:
                    self.vnc_sessions.pop(k, None)
                    continue
                if hmac.compare_digest(k, candidate):
                    return True
        return False

    def stop_vnc(self, *, reason: str = "stopped") -> dict:
        """Synchronously destroy VNC process, disconnect all WebSockets, and wipe all OTKs & Cookies."""
        with self.lock:
            proc = self.vnc_proc
            ws_conns = list(self.vnc_ws_connections)
            self.vnc_ws_connections.clear()
            otks_cleared = len(self.vnc_otks)
            sessions_cleared = len(self.vnc_sessions)
            self.vnc_otks.clear()
            self.vnc_sessions.clear()
            pw_file = self.vnc_passwd_file
            self.vnc_passwd_file = ""
            self.vnc_password = ""
            self.vnc_proc = None
            was_running = self.vnc_running
            self.vnc_running = False
            self.vnc_lease_id = ""
            self.vnc_owner = ""

        for sock, stop_ev in ws_conns:
            try:
                stop_ev.set()
            except Exception:
                pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

        if proc is not None:
            _terminate_process_tree(proc)

        if pw_file and os.path.exists(pw_file):
            try:
                os.remove(pw_file)
            except OSError:
                pass

        return {
            "ok": True,
            "was_running": was_running,
            "reason": reason,
            "ws_disconnected": len(ws_conns),
            "otks_cleared": otks_cleared,
            "sessions_cleared": sessions_cleared,
        }

    def run_desktop(self, payload: dict) -> dict:
        """Unified cross-platform desktop control primitive."""
        if not self.enable_desktop:
            raise ValueError("Desktop is disabled on this worker (enable_desktop=false).")
        action = str(payload.get("action") or "screens").strip().lower()
        if action == "screens":
            return {"ok": True, "os": self.os_mode, "screens": desktop_list_screens()}
        if action == "screenshot":
            png = desktop_capture_screenshot(
                mode=str(payload.get("mode") or "desktop"),
                hwnd=_parse_linux_window_id(payload.get("hwnd") or payload.get("window_id")) or None,
                x=int(payload["x"]) if payload.get("x") is not None else None,
                y=int(payload["y"]) if payload.get("y") is not None else None,
                w=int(payload["w"]) if payload.get("w") is not None else None,
                h=int(payload["h"]) if payload.get("h") is not None else None,
            )
            if payload.get("overlay"):
                events = payload.get("input_events")
                if events is None:
                    events = self.get_input_history(clear=False)
                png = render_debug_overlay(png, input_events=events, boxes=payload.get("boxes"))
            return {
                "ok": True,
                "os": self.os_mode,
                "bytes": len(png),
                "png_b64": base64.b64encode(png).decode("ascii"),
            }
        if action == "wait_stable":
            mode = str(payload.get("mode") or "desktop")
            hwnd = _parse_linux_window_id(payload.get("hwnd") or payload.get("window_id")) or None
            x = int(payload["x"]) if payload.get("x") is not None else None
            y = int(payload["y"]) if payload.get("y") is not None else None
            w = int(payload["w"]) if payload.get("w") is not None else None
            h = int(payload["h"]) if payload.get("h") is not None else None
            return desktop_wait_stable(
                lambda: desktop_capture_screenshot(mode=mode, hwnd=hwnd, x=x, y=y, w=w, h=h),
                poll_ms=int(payload.get("poll_ms") or 200),
                stable_ms=int(payload.get("stable_ms") or 500),
                max_wait_ms=int(payload.get("max_wait_ms") or 8000),
                mae_threshold=float(payload.get("mae_threshold") if payload.get("mae_threshold") is not None else 0.5),
                include_png=bool(payload.get("include_png", True)),
            )
        if action == "compare_collage":
            before_b64 = str(payload.get("before_b64") or "").strip()
            after_b64 = str(payload.get("after_b64") or "").strip()
            if not before_b64 and payload.get("before_path"):
                p_before = self._resolve_workspace_path(str(payload["before_path"]))
                with open(p_before, "rb") as fh:
                    before_png = fh.read()
            elif before_b64:
                before_png = base64.b64decode(before_b64)
            else:
                raise ValueError("'before_b64' or 'before_path' is required for compare_collage.")
            if not after_b64 and payload.get("after_path"):
                p_after = self._resolve_workspace_path(str(payload["after_path"]))
                with open(p_after, "rb") as fh:
                    after_png = fh.read()
            elif after_b64:
                after_png = base64.b64decode(after_b64)
            else:
                after_png = desktop_capture_screenshot(mode=str(payload.get("capture_mode") or "desktop"))
            events = None
            if payload.get("overlay"):
                events = payload.get("input_events")
                if events is None:
                    events = self.get_input_history(clear=False)
            return compose_compare_collage(
                before_png,
                after_png,
                mode=str(payload.get("mode") or "side_by_side"),
                title=str(payload.get("title") or ""),
                before_label=str(payload.get("before_label") or "Before"),
                after_label=str(payload.get("after_label") or "After"),
                input_events=events,
                boxes=payload.get("boxes"),
            )
        if action == "input_history":
            return {"ok": True, "events": self.get_input_history(clear=bool(payload.get("clear", False)))}
        if action == "burst_shot":
            return desktop_burst_screenshot(payload)
        if action in ("windows", "list_windows"):
            return desktop_window_action({"action": "list"})
        if action == "window":
            sub = dict(payload)
            sub["action"] = str(payload.get("window_action") or "list")
            return desktop_window_action(sub)
        if action in ("focus", "maximize", "restore", "minimize", "close"):
            return desktop_window_action(payload)
        if action == "input":
            sub = dict(payload)
            sub["action"] = str(payload.get("input_action") or "")
            res = desktop_input_action(sub)
            self.record_input_event(sub)
            return res
        if action in ("move", "click", "double_click", "right_click", "drag", "wheel", "keys"):
            res = desktop_input_action(payload)
            self.record_input_event(payload)
            return res
        raise ValueError(f"Unknown desktop action: {action!r}")

    def status_snapshot(self) -> dict:
        now = time.time()
        with self.lock:
            idle_rem = max(0.0, self.idle_timeout_sec - (now - self.last_activity_at))
            total_rem = max(0.0, self.max_duration_sec - (now - self.started_at))
            apps = [a.to_dict() for a in self.apps.values()]
            active_execs = list(self.active_execs.keys())
            pool_state = self.pool_state
            lease_owner = self.lease_owner
            lease_id = self.lease_id
            lease_expires_at = self.lease_expires_at
            max_dur_reached = self.max_duration_reached
        head = ""
        try:
            head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=self.workspace_dir, text=True, stderr=subprocess.DEVNULL
            ).strip()
        except Exception:
            pass
        screens = []
        if self.enable_desktop:
            try:
                screens = desktop_list_screens()
            except Exception:
                pass
        return {
            "ok": True,
            "platform": sys.platform,
            "os_mode": self.os_mode,
            "enable_desktop": self.enable_desktop,
            "cargo_incremental": self.enforce_incremental,
            "workspace_dir": self.workspace_dir,
            "active_repo": self.active_repo,
            "home_repo": self.home_repo,
            "worker_repo": self.worker_repo,
            "registry_repo": self.registry_repo,
            "warm_repos": sorted(self.repo_workspaces.keys()),
            "head": head,
            "uptime_sec": round(now - self.started_at, 1),
            "idle_timeout_sec": self.idle_timeout_sec,
            "idle_remaining_sec": round(idle_rem, 1),
            "total_remaining_sec": round(total_rem, 1),
            "pool_state": pool_state,
            "capabilities": self.capabilities(),
            "lease_owner": lease_owner,
            "lease_id": lease_id,
            "lease_expires_at": lease_expires_at,
            "lease_remaining_sec": max(0, int(lease_expires_at - now)) if lease_expires_at > 0 else 0,
            "max_duration_reached": max_dur_reached,
            "active_exec_count": len(active_execs),
            "active_exec_ids": active_execs,
            "vnc_running": self.vnc_running,
            "vnc_ws_count": len(self.vnc_ws_connections),
            "active_recording": self.active_rec_id,
            "screens": screens,
            "apps": apps,
        }


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(state: BridgeState):
    class LiveDesktopHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def _send_json(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, code: int, content_type: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization") or ""
            expected = f"Bearer {state.bearer_token}"
            if not hmac.compare_digest(auth, expected):
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return False
            state.touch()
            return True

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            if length > 8 * 1024 * 1024:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def _get_vnc_cookie(self) -> str:
            raw_cookie = self.headers.get("Cookie") or ""
            if not raw_cookie:
                return ""
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:
                return ""
            morsel = jar.get("vnc_session")
            return morsel.value if morsel is not None else ""

        def _handle_vnc_get(self, parsed) -> None:
            path = parsed.path
            if path == "/vnc/login":
                qs = urllib.parse.parse_qs(parsed.query)
                otk = (qs.get("otk") or [""])[0]
                session_token = state.vnc_consume_otk(otk)
                if not session_token:
                    self._send_json(403, {"ok": False, "error": "Invalid, expired, or already-used OTK."})
                    return
                self.send_response(302)
                self.send_header(
                    "Set-Cookie",
                    f"vnc_session={session_token}; HttpOnly; Secure; SameSite=Strict; Path=/vnc; Max-Age={DEFAULT_VNC_COOKIE_TTL_SEC}",
                )
                self.send_header("Cache-Control", "no-store")
                self.send_header("Location", "/vnc/vnc.html?path=vnc/ws&resize=scale&autoconnect=1")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            session_token = self._get_vnc_cookie()
            if not state.vnc_validate_session(session_token):
                self._send_json(403, {"ok": False, "error": "Valid vnc_session cookie required."})
                return

            if path == "/vnc/ws":
                upgrade = (self.headers.get("Upgrade") or "").strip().lower()
                ws_key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
                if upgrade != "websocket" or not ws_key:
                    self._send_json(400, {"ok": False, "error": "WebSocket upgrade headers required."})
                    return
                accept = compute_ws_accept(ws_key)
                req_proto = (self.headers.get("Sec-WebSocket-Protocol") or "").strip()
                resp_lines = [
                    "HTTP/1.1 101 Switching Protocols",
                    "Upgrade: websocket",
                    "Connection: Upgrade",
                    f"Sec-WebSocket-Accept: {accept}",
                ]
                if "binary" in [p.strip().lower() for p in req_proto.split(",") if p.strip()]:
                    resp_lines.append("Sec-WebSocket-Protocol: binary")
                resp_lines.append("")
                resp_lines.append("")
                self.connection.sendall("\r\n".join(resp_lines).encode("ascii"))
                self.close_connection = True
                stop_ev = threading.Event()
                state.register_vnc_ws(self.connection, stop_ev)
                try:
                    bridge_websocket_to_tcp(
                        self.connection,
                        "127.0.0.1",
                        state.vnc_port,
                        stop_event=stop_ev,
                        on_client_activity=state.record_vnc_activity,
                    )
                finally:
                    state.unregister_vnc_ws(self.connection, stop_ev)
                return

            novnc_root = state.novnc_dir or find_novnc_dir(state.cache_dir)
            if not novnc_root or not os.path.isdir(novnc_root):
                self._send_json(503, {"ok": False, "error": "noVNC static assets directory not found."})
                return
            rel = path[len("/vnc/"):] if path.startswith("/vnc/") else ""
            if not rel or rel.endswith("/"):
                rel = "vnc.html"
            root_real = os.path.realpath(novnc_root)
            target_real = os.path.realpath(os.path.join(root_real, rel))
            if os.path.commonpath([root_real, target_real]) != root_real or not os.path.isfile(target_real):
                self._send_json(404, {"ok": False, "error": "VNC asset not found."})
                return
            mime, _ = mimetypes.guess_type(target_real)
            with open(target_real, "rb") as fh:
                data = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/healthz":
                self._send_json(200, {"ok": True})
                return
            if parsed.path == "/vnc" or parsed.path.startswith("/vnc/"):
                self._handle_vnc_get(parsed)
                return
            if not self._check_auth():
                return
            try:
                if parsed.path == "/status":
                    self._send_json(200, state.status_snapshot())
                    return
                if parsed.path == "/pool/list":
                    self._send_json(200, {"ok": True, "workers": [state.pool_metadata()]})
                    return
                if parsed.path == "/exec/output":
                    qs = urllib.parse.parse_qs(parsed.query)
                    exec_id = (qs.get("exec_id") or [""])[0]
                    stream = (qs.get("stream") or ["stdout"])[0]
                    offset = int((qs.get("offset") or ["0"])[0])
                    limit = int((qs.get("limit") or [str(DEFAULT_EXEC_MAX_BYTES)])[0])
                    self._send_json(
                        200,
                        state.get_exec_output_page(exec_id=exec_id, stream=stream, offset=offset, limit=limit),
                    )
                    return
                if parsed.path == "/uia":
                    qs = urllib.parse.parse_qs(parsed.query)
                    hwnd = int(qs["hwnd"][0]) if "hwnd" in qs and qs["hwnd"][0] else None
                    max_depth = int(qs["max_depth"][0]) if "max_depth" in qs and qs["max_depth"][0] else 5
                    max_nodes = int(qs["max_nodes"][0]) if "max_nodes" in qs and qs["max_nodes"][0] else 200
                    self._send_json(200, win_uia_tree(hwnd=hwnd, max_depth=max_depth, max_nodes=max_nodes))
                    return
                if parsed.path == "/screenshot":
                    if not state.enable_desktop:
                        self._send_json(400, {"ok": False, "error": "Desktop is disabled (enable_desktop=false)."})
                        return
                    qs = urllib.parse.parse_qs(parsed.query)
                    mode = (qs.get("mode") or ["desktop"])[0]
                    hwnd = _parse_linux_window_id(qs["hwnd"][0]) if "hwnd" in qs and qs["hwnd"][0] else None
                    x = int(qs["x"][0]) if "x" in qs and qs["x"][0] else None
                    y = int(qs["y"][0]) if "y" in qs and qs["y"][0] else None
                    w = int(qs["w"][0]) if "w" in qs and qs["w"][0] else None
                    h = int(qs["h"][0]) if "h" in qs and qs["h"][0] else None
                    png = desktop_capture_screenshot(mode=mode, hwnd=hwnd, x=x, y=y, w=w, h=h)
                    if (qs.get("overlay") or [""])[0].strip().lower() in ("1", "true", "yes"):
                        png = render_debug_overlay(png, input_events=state.get_input_history(clear=False))
                    self._send_bytes(200, "image/png", png)
                    return
                if parsed.path == "/record/download":
                    qs = urllib.parse.parse_qs(parsed.query)
                    rec_id = (qs.get("rec_id") or qs.get("id") or [""])[0]
                    fpath, ct, size_bytes, sha256, fname = state.get_record_download(rec_id)
                    self.send_response(200)
                    self.send_header("Content-Type", ct)
                    self.send_header("Content-Length", str(size_bytes))
                    if sha256:
                        self.send_header("X-Content-SHA256", sha256)
                    self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                    self.end_headers()
                    with open(fpath, "rb") as fh:
                        for chunk in iter(lambda: fh.read(STREAM_CHUNK_BYTES), b""):
                            self.wfile.write(chunk)
                    return
                self._send_json(404, {"ok": False, "error": f"Unknown path: {parsed.path}"})
            except FileNotFoundError as exc:
                self._send_json(404, {"ok": False, "error": state.redact(str(exc))})
            except KeyError as exc:
                self._send_json(404, {"ok": False, "error": state.redact(str(exc))})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": state.redact(str(exc))})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": state.redact(str(exc))})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if not self._check_auth():
                return
            try:
                payload = self._read_json()
                if parsed.path == "/exec":
                    self._send_json(200, state.run_exec(payload))
                    return
                if parsed.path == "/exec/kill":
                    self._send_json(200, state.kill_exec(str(payload.get("exec_id") or "").strip()))
                    return
                if parsed.path == "/sync":
                    self._send_json(200, state.run_sync(payload))
                    return
                if parsed.path == "/sync-exec":
                    self._send_json(200, state.run_sync_exec(payload))
                    return
                if parsed.path == "/git-sync":
                    self._send_json(200, state.run_git_sync(payload))
                    return
                if parsed.path == "/repo/switch":
                    self._send_json(
                        200,
                        state.switch_repo(
                            str(payload.get("repo") or ""),
                            ref=str(payload.get("ref") or ""),
                            remote_url=str(payload.get("remote_url") or ""),
                        ),
                    )
                    return
                if parsed.path == "/fs":
                    self._send_json(200, state.run_fs(payload))
                    return
                if parsed.path in ("/pool/acquire", "/acquire"):
                    self._send_json(200, state.pool_acquire(payload))
                    return
                if parsed.path in ("/pool/heartbeat", "/heartbeat"):
                    self._send_json(200, state.pool_heartbeat(payload))
                    return
                if parsed.path in ("/pool/release", "/release"):
                    self._send_json(200, state.pool_release(payload))
                    return
                if parsed.path in ("/pool/set-idle-timeout", "/set-idle-timeout"):
                    self._send_json(200, state.set_idle_timeout(payload))
                    return
                if parsed.path == "/desktop":
                    self._send_json(200, state.run_desktop(payload))
                    return
                if parsed.path == "/burst-shot":
                    if not state.enable_desktop:
                        self._send_json(400, {"ok": False, "error": "Desktop is disabled (enable_desktop=false)."})
                        return
                    self._send_json(200, desktop_burst_screenshot(payload))
                    return
                if parsed.path == "/window":
                    if not state.enable_desktop:
                        self._send_json(400, {"ok": False, "error": "Desktop is disabled (enable_desktop=false)."})
                        return
                    self._send_json(200, desktop_window_action(payload))
                    return
                if parsed.path == "/input":
                    if not state.enable_desktop:
                        self._send_json(400, {"ok": False, "error": "Desktop is disabled (enable_desktop=false)."})
                        return
                    res = desktop_input_action(payload)
                    state.record_input_event(payload)
                    self._send_json(200, res)
                    return
                if parsed.path == "/record/start":
                    self._send_json(200, state.record_start(payload))
                    return
                if parsed.path == "/record/stop":
                    self._send_json(200, state.record_stop(payload))
                    return
                if parsed.path == "/vnc/start":
                    self._send_json(200, state.vnc_start(payload))
                    return
                if parsed.path == "/vnc/stop":
                    self._send_json(200, state.stop_vnc(reason="client_requested"))
                    return
                if parsed.path == "/app":
                    action = str(payload.get("action") or "start").strip().lower()
                    if action == "start":
                        self._send_json(200, {"ok": True, "app": state.start_app(payload)})
                    elif action == "logs":
                        app_id = str(payload.get("app_id") or "").strip()
                        tail = int(payload.get("tail_bytes") or 16384)
                        self._send_json(200, {"ok": True, "app": state.get_app_logs(app_id, tail_bytes=tail)})
                    elif action == "stop":
                        app_id = str(payload.get("app_id") or "").strip()
                        self._send_json(200, {"ok": True, "app": state.stop_app(app_id)})
                    else:
                        self._send_json(400, {"ok": False, "error": f"Unknown app action: {action}"})
                    return
                if parsed.path == "/shutdown":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "message": "Shutting down live-devbox session.",
                            "pool_state": state.pool_state,
                            "max_duration_reached": state.max_duration_reached,
                        },
                    )
                    threading.Thread(
                        target=lambda: (time.sleep(0.2), state.request_shutdown("client_requested")),
                        daemon=True,
                    ).start()
                    return
                self._send_json(404, {"ok": False, "error": f"Unknown path: {parsed.path}"})
            except PoolConflictError as exc:
                self._send_json(409, {"ok": False, "error": state.redact(str(exc)), **exc.extra})
            except FileNotFoundError as exc:
                self._send_json(404, {"ok": False, "error": state.redact(str(exc))})
            except KeyError as exc:
                self._send_json(404, {"ok": False, "error": state.redact(str(exc))})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": state.redact(str(exc))})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": state.redact(str(exc))})

    return LiveDesktopHandler


def start_cloudflared_tunnel(port: int, *, cache_dir: str | None = None, timeout: int = 45) -> tuple[subprocess.Popen, str]:
    """Start an ephemeral cloudflared quick tunnel and return (proc, https_url) without logging URL."""
    cf_bin = shutil.which("cloudflared")
    if not cf_bin:
        dest_dir = cache_dir or tempfile.gettempdir()
        os.makedirs(dest_dir, exist_ok=True)
        cf_bin = os.path.join(dest_dir, "cloudflared.exe" if sys.platform == "win32" else "cloudflared")
        if not os.path.exists(cf_bin):
            url = CLOUDFLARED_WIN_URL if sys.platform == "win32" else CLOUDFLARED_LINUX_URL
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as resp, open(cf_bin, "wb") as out:
                shutil.copyfileobj(resp, out)
            if sys.platform != "win32":
                os.chmod(cf_bin, 0o755)

    proc = subprocess.Popen(
        [cf_bin, "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=build_sanitized_env(),
    )
    deadline = time.time() + timeout
    assert proc.stdout is not None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"cloudflared exited early with code {proc.returncode}")
        line = proc.stdout.readline()
        if not line:
            time.sleep(0.2)
            continue
        m = TUNNEL_URL_RE.search(line)
        if m:
            def _drain(stream) -> None:
                try:
                    for _ in stream:
                        pass
                except Exception:
                    pass

            threading.Thread(target=_drain, args=(proc.stdout,), daemon=True).start()
            return proc, m.group(0)
    proc.terminate()
    raise TimeoutError("Timed out waiting for cloudflared quick tunnel URL.")


def start_watchdog(state: BridgeState, check_interval: float = 1.0) -> threading.Thread:
    """Smart watchdog: pauses idle timer during active execs, auto-reclaims expired leases, and drains at max_duration."""
    def _watch() -> None:
        while not state.shutdown_event.is_set():
            now = time.time()
            # Reclaim expired leases automatically
            state.reclaim_expired_lease_if_needed()

            stop_idle_vnc = False
            lease_extended = False
            with state.lock:
                vnc_active = state._has_active_vnc_activity_locked(now)
                if state.vnc_running and not vnc_active and (now - state.vnc_last_activity_at) >= state.vnc_idle_timeout_sec:
                    stop_idle_vnc = True
                busy = (len(state.active_execs) > 0) or vnc_active
                if busy:
                    # Pause idle timer while any /exec command or active Web VNC session is running
                    state.last_activity_at = now
                if (
                    vnc_active
                    and state.pool_state == "leased"
                    and state.lease_expires_at > 0
                    and (state.lease_expires_at - now) <= 120
                    and not state.max_duration_reached
                ):
                    state.lease_expires_at = int(now + 600)
                    lease_extended = True
                idle_elapsed = now - state.last_activity_at
                total_elapsed = now - state.started_at
                idle_limit = state.idle_timeout_sec
                max_limit = state.max_duration_sec
                draining_since = state.draining_since
                drain_grace = state.drain_grace_sec
            if stop_idle_vnc:
                state.stop_vnc(reason="vnc_idle_timeout")
            if lease_extended:
                state._notify_metadata_change()

            if total_elapsed >= max_limit:
                state.enter_draining()
                # Wait for in-flight exec to finish (up to drain_grace_sec) before exiting cleanly
                if not busy or (draining_since > 0 and (now - draining_since) >= drain_grace):
                    state.request_shutdown("max_duration_reached")
                    return
            elif not busy and idle_elapsed >= idle_limit:
                state.request_shutdown(f"idle_timeout ({idle_limit}s)")
                return

            state.shutdown_event.wait(check_interval)

    t = threading.Thread(target=_watch, daemon=True)
    t.start()
    return t


class _NoAuthRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return urllib.request.Request(newurl, headers={"User-Agent": UA})


def download_release_asset_bytes(asset_url: str, token: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(
        asset_url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/octet-stream",
            "User-Agent": UA,
        },
    )
    opener = urllib.request.build_opener(_NoAuthRedirect())
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def upload_release_asset_bytes(
    upload_base: str,
    token: str,
    asset_name: str,
    data: bytes,
    content_type: str = "application/octet-stream",
) -> int:
    upload_url = f"{upload_base}?name={urllib.parse.quote(asset_name)}"
    uploaded = _gh_api("POST", upload_url, token, body=data, content_type=content_type, timeout=60)
    assert isinstance(uploaded, dict)
    return int(uploaded["id"])


def compute_relay_poll_interval(
    base_interval: float,
    idle_secs: float,
    *,
    remaining: int | None = None,
) -> float:
    """Adaptive relay poll interval: fast when active, backs off when idle or low on quota."""
    if idle_secs >= 180.0:
        interval = max(base_interval, 15.0)
    elif idle_secs >= 30.0:
        interval = max(base_interval, 5.0)
    else:
        interval = base_interval
    if remaining is not None:
        if remaining < 100:
            interval = max(interval, 60.0)
        elif remaining < 500:
            interval = max(interval, 15.0)
    return interval


def run_github_relay_loop(
    state: BridgeState,
    *,
    repo: str,
    token: str,
    run_id: str,
    local_port: int,
    bearer: str,
    poll_interval: float = 1.5,
    token_getter=None,
) -> None:
    """Poll TARGET_REPO's private draft release `ci-live-sessions` for cmd-<run_id>-*.json assets.

    Uses If-None-Match (ETag) conditional GETs so unchanged 304 responses consume
    0 primary rate limit, plus adaptive idle backoff and rate-limit header throttling.
    """
    cmd_prefix = f"cmd-{run_id}-"
    cur_token = token_getter() if token_getter else token
    release = ensure_session_draft_release(repo, cur_token)
    release_id = release["id"]
    upload_base = str(release.get("upload_url") or "").split("{", 1)[0]
    assets_url = f"https://api.github.com/repos/{repo}/releases/{release_id}/assets?per_page=100"

    relay_state = {
        "cached_etag": None,
        "last_activity": time.monotonic(),
    }
    relay_lock = threading.Lock()
    last_token = cur_token
    last_remaining: int | None = None

    def _dispatch_command(req_id: str, cmd_obj: dict) -> None:
        method = str(cmd_obj.get("method") or "GET").upper()
        path = str(cmd_obj.get("path") or "/status")
        payload = cmd_obj.get("payload")
        timeout_sec = min(max(int(cmd_obj.get("timeout") or 180), 5), 1830)
        body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Authorization": f"Bearer {bearer}"}
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"
        local_req = urllib.request.Request(
            f"http://127.0.0.1:{local_port}{path}",
            data=body_bytes,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(local_req, timeout=timeout_sec) as resp:
                resp_bytes = resp.read()
                ct = resp.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as err:
            resp_bytes = err.read()
            ct = "application/json"
        except Exception as exc:
            resp_bytes = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8")
            ct = "application/json"

        ct_low = ct.lower()
        if "video/mp4" in ct_low:
            ext, up_ct = "mp4", "video/mp4"
        elif "image/webp" in ct_low:
            ext, up_ct = "webp", "image/webp"
        elif "image/gif" in ct_low:
            ext, up_ct = "gif", "image/gif"
        elif "image/png" in ct_low:
            ext, up_ct = "png", "image/png"
        else:
            ext, up_ct = "json", "application/json"
        try:
            tok = token_getter() if token_getter else token
            upload_release_asset_bytes(
                upload_base,
                tok,
                f"resp-{run_id}-{req_id}.{ext}",
                resp_bytes,
                content_type=up_ct,
            )
            with relay_lock:
                # Force fresh list on next poll since we mutated the release assets.
                relay_state["cached_etag"] = None
                relay_state["last_activity"] = time.monotonic()
        except Exception as exc:
            print(f"Warn: github-relay response upload error ({req_id}): {exc}", file=sys.stderr, flush=True)

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="relay-cmd")
    try:
        while not state.shutdown_event.is_set():
            sleep_override: float | None = None
            try:
                cur_token = token_getter() if token_getter else token
                with relay_lock:
                    if cur_token != last_token:
                        # ETags are scoped per token on GitHub; clear cached ETag on token rotation.
                        relay_state["cached_etag"] = None
                        last_token = cur_token
                    etag_in = relay_state["cached_etag"]

                status, data, etag_out, rl = _gh_api_conditional(
                    "GET",
                    assets_url,
                    cur_token,
                    etag=etag_in,
                    timeout=20,
                )
                with relay_lock:
                    if relay_state["cached_etag"] == etag_in:
                        relay_state["cached_etag"] = etag_out
                if rl.get("remaining") is not None:
                    last_remaining = rl["remaining"]

                assets = [] if status == 304 else (data or [])
                cmd_assets = [
                    a for a in assets
                    if str(a.get("name") or "").startswith(cmd_prefix) and str(a.get("name") or "").endswith(".json")
                ]
                cmd_assets.sort(key=lambda a: a.get("created_at") or "")
                if cmd_assets:
                    with relay_lock:
                        relay_state["last_activity"] = time.monotonic()
                for asset in cmd_assets:
                    if state.shutdown_event.is_set():
                        break
                    name = str(asset["name"])
                    req_id = name[len(cmd_prefix):-len(".json")]
                    try:
                        raw_cmd = download_release_asset_bytes(asset["url"], cur_token)
                        cmd_obj = json.loads(raw_cmd.decode("utf-8"))
                    finally:
                        delete_handshake_asset(repo, cur_token, int(asset["id"]))
                    with relay_lock:
                        relay_state["cached_etag"] = None
                        relay_state["last_activity"] = time.monotonic()
                    executor.submit(_dispatch_command, req_id, cmd_obj)

                # Periodically reap stale resp-<run_id>-* assets using the bridge's App token
                # so the shared draft release stays small (<= 30 assets) and clients never spend PAT REST quota on DELETE.
                if status != 304 and assets:
                    resp_prefix = f"resp-{run_id}-"
                    now_epoch = time.time()
                    own_resps = [
                        a for a in assets
                        if str(a.get("name") or "").startswith(resp_prefix) and a.get("id") is not None
                    ]
                    own_resps.sort(key=lambda a: a.get("created_at") or "")
                    reap_ids: list[int] = []
                    for idx, a in enumerate(own_resps):
                        excess = len(own_resps) - idx > 15
                        created_raw = str(a.get("created_at") or "").strip()
                        too_old = False
                        if created_raw:
                            try:
                                ts_str = created_raw[:-1] + "+00:00" if created_raw.endswith("Z") else created_raw
                                from datetime import datetime as _dt
                                too_old = (now_epoch - _dt.fromisoformat(ts_str).timestamp()) >= 180.0
                            except Exception:
                                too_old = False
                        if excess or too_old:
                            reap_ids.append(int(a["id"]))
                    if reap_ids:
                        for rid in reap_ids[:10]:
                            delete_handshake_asset(repo, cur_token, rid)
                        with relay_lock:
                            relay_state["cached_etag"] = None
            except urllib.error.HTTPError as err:
                rl = _parse_rate_limit_headers(err.headers)
                if err.code == 401 and token_getter is not None:
                    try:
                        token_getter(force_refresh=True)
                        with relay_lock:
                            relay_state["cached_etag"] = None
                    except Exception:
                        pass
                elif err.code in (403, 429):
                    retry_after = rl.get("retry_after")
                    reset_ts = rl.get("reset")
                    if retry_after:
                        sleep_override = float(max(retry_after, 5))
                    elif rl.get("remaining") == 0 and reset_ts:
                        sleep_override = float(max(min(reset_ts - int(time.time()) + 2, 300), 15))
                    else:
                        sleep_override = 60.0
                print(f"Warn: github-relay HTTP {err.code}: {err.reason}", file=sys.stderr, flush=True)
            except Exception as exc:
                print(f"Warn: github-relay poll error: {exc}", file=sys.stderr, flush=True)

            with relay_lock:
                idle_secs = time.monotonic() - relay_state["last_activity"]
            wait_sec = sleep_override if sleep_override is not None else compute_relay_poll_interval(
                poll_interval, idle_secs, remaining=last_remaining
            )
            state.shutdown_event.wait(wait_sec)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def cleanup_run_assets(repo: str, token: str, run_id: str) -> None:
    """Remove all ephemeral session/cmd/resp assets belonging to run_id across all draft releases."""
    try:
        releases = _list_session_draft_releases(repo, token)
        if not releases:
            releases = [ensure_session_draft_release(repo, token)]
        prefixes = (f"session-{run_id}.", f"cmd-{run_id}-", f"resp-{run_id}-")
        for idx, release in enumerate(releases):
            release_id = release["id"]
            assets = _gh_api(
                "GET",
                f"https://api.github.com/repos/{repo}/releases/{release_id}/assets?per_page=100",
                token,
                timeout=20,
            ) or []
            remaining = len(assets)
            for a in assets:
                if str(a.get("name") or "").startswith(prefixes):
                    delete_handshake_asset(repo, token, int(a["id"]))
                    remaining -= 1
            if idx > 0 and remaining <= 0:
                try:
                    _gh_api(
                        "DELETE",
                        f"https://api.github.com/repos/{repo}/releases/{release_id}",
                        token,
                    )
                except Exception:
                    pass
    except Exception:
        pass


def prune_stale_session_assets(
    repo: str,
    token: str,
    *,
    worker_repo: str = "",
    worker_token: str = "",
    shared_registry: bool = False,
    current_run_id: str = "",
    max_runs_to_check: int = 10,
) -> list[str]:
    """Best-effort sweep of zombie session/cmd/resp assets left by hard-killed (OOM/evicted) runs."""
    pruned: list[str] = []
    runs_repo = (worker_repo or repo).strip()
    runs_token = (worker_token or token).strip()
    try:
        release = ensure_session_draft_release(repo, token)
        release_id = release["id"]
        assets = _gh_api(
            "GET",
            f"https://api.github.com/repos/{repo}/releases/{release_id}/assets?per_page=100",
            token,
            timeout=20,
        ) or []
        by_run: dict[str, list[int]] = {}
        for a in assets:
            name = str(a.get("name") or "")
            m = re.match(r"^(?:session|cmd|resp)-([0-9]+)(?:\.|-)", name)
            if not m:
                continue
            rid = m.group(1)
            if rid == current_run_id:
                continue
            by_run.setdefault(rid, []).append(int(a["id"]))

        for rid in list(by_run.keys())[:max_runs_to_check]:
            is_dead = False
            try:
                run_info = _gh_api(
                    "GET",
                    f"https://api.github.com/repos/{runs_repo}/actions/runs/{rid}",
                    runs_token,
                    timeout=15,
                )
                if isinstance(run_info, dict) and run_info.get("status") == "completed":
                    is_dead = True
            except urllib.error.HTTPError as err:
                # In a shared cross-org registry, 404 on our worker_repo means the run belongs to another org's worker.
                if err.code == 404 and not shared_registry:
                    is_dead = True
            except Exception:
                continue
            if is_dead:
                for aid in by_run[rid]:
                    delete_handshake_asset(repo, token, aid)
                pruned.append(rid)
    except Exception:
        pass
    return pruned


def main(argv: list[str] | None = None) -> int:
    cli_args = sys.argv[1:] if argv is None else argv
    workspace_dir = os.environ.get("LIVE_DESKTOP_WORKSPACE") or os.getcwd()
    port = int(os.environ.get("LIVE_DESKTOP_PORT") or "8787")
    idle_min = int(os.environ.get("LIVE_DESKTOP_IDLE_MINUTES") or "45")
    max_min = int(os.environ.get("LIVE_DESKTOP_MAX_MINUTES") or "330")
    target_repo = os.environ.get("TARGET_REPO", "").strip()
    target_token = os.environ.get("TARGET_TOKEN", "").strip()
    worker_repo = (os.environ.get("LIVE_DESKTOP_WORKER_REPO") or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    registry_repo = os.environ.get("POOL_REGISTRY_REPO", "").strip() or target_repo
    shared_registry = bool(registry_repo and target_repo and registry_repo.lower() != target_repo.lower())
    run_id = os.environ.get("GITHUB_RUN_ID", "local").strip()
    sha = os.environ.get("LIVE_DESKTOP_SHA", "").strip()
    ref = os.environ.get("LIVE_DESKTOP_REF", "").strip()
    os_mode = (os.environ.get("LIVE_DESKTOP_OS_MODE") or detect_default_os_mode()).strip().lower()
    raw_desktop = os.environ.get("LIVE_DESKTOP_ENABLE_DESKTOP", "").strip().lower()
    enable_desktop = (os_mode == "windows") if raw_desktop == "" else (raw_desktop in ("true", "1", "yes", "on"))
    runner_label = os.environ.get("LIVE_DESKTOP_RUNNER", "").strip()
    raw_inc = os.environ.get("LIVE_DESKTOP_CARGO_INCREMENTAL", "true").strip().lower()
    enforce_incremental = raw_inc in ("", "true", "1", "yes", "on")
    cache_dir = os.environ.get("LIVE_DESKTOP_CACHE_DIR") or None
    transport = (os.environ.get("LIVE_DESKTOP_TRANSPORT") or "auto").strip().lower()
    app_id = os.environ.get("TARGET_APP_ID", "").strip()
    app_private_key = os.environ.get("TARGET_APP_PRIVATE_KEY", "").strip()

    from gh_app_token import TokenProvider
    token_provider = TokenProvider(
        static_token=target_token,
        app_id=app_id,
        private_key_pem=app_private_key,
        target_repo=target_repo,
    )
    if target_repo and (target_token or token_provider.can_refresh):
        target_token = token_provider.get_token()

    def _get_registry_token(*, force_refresh: bool = False) -> str:
        if not registry_repo:
            return ""
        return token_provider.get_token_for_repo(registry_repo, force_refresh=force_refresh)

    if "--cleanup-only" in cli_args:
        reg_tok = _get_registry_token() if (registry_repo and (target_token or token_provider.has_app_credentials)) else ""
        if registry_repo and reg_tok and run_id:
            cleanup_run_assets(registry_repo, reg_tok, run_id)
            print(f"==> Cleanup-only completed for run '{run_id}' on '{registry_repo}'.", flush=True)
        return 0

    bearer = secrets.token_urlsafe(32)
    publish_lock = threading.Lock()
    handshake_base: dict = {}
    asset_name = f"session-{run_id}.json"

    def _republish_metadata(pool_meta: dict) -> None:
        tok = _get_registry_token() if (registry_repo and (target_token or token_provider.has_app_credentials)) else ""
        if not registry_repo or not tok or not handshake_base:
            return
        with publish_lock:
            merged = dict(handshake_base)
            merged.update(pool_meta)
            merged["updated_at"] = int(time.time())
            publish_handshake_asset(registry_repo, tok, asset_name, merged)

    state = BridgeState(
        workspace_dir=workspace_dir,
        bearer_token=bearer,
        idle_timeout_sec=idle_min * 60,
        max_duration_sec=max_min * 60,
        target_repo=target_repo,
        target_token=target_token,
        os_mode=os_mode,
        enable_desktop=enable_desktop,
        runner_label=runner_label,
        run_id=run_id,
        enforce_incremental=enforce_incremental,
        on_metadata_change=_republish_metadata,
        worker_repo=worker_repo,
        registry_repo=registry_repo,
        token_getter=token_provider.get_token_for_repo,
        cache_dir=cache_dir,
    )

    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state))
    actual_port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    start_watchdog(state)

    tunnel_proc = None
    tunnel_lock = threading.Lock()

    def _ensure_cloudflared_on_demand() -> str:
        nonlocal tunnel_proc
        with tunnel_lock:
            if state.tunnel_url and tunnel_proc is not None and tunnel_proc.poll() is None:
                return state.tunnel_url
            proc_new, url_new = start_cloudflared_tunnel(actual_port, cache_dir=cache_dir)
            tunnel_proc = proc_new
            state.tunnel_url = url_new.rstrip("/")
            return state.tunnel_url

    state.ensure_tunnel_fn = _ensure_cloudflared_on_demand
    try:
        if not target_repo or not target_token:
            raise RuntimeError("TARGET_REPO and TARGET_TOKEN are required to publish private session handshake.")

        print(
            f"==> Live-devbox bridge listening locally on 127.0.0.1:{actual_port} "
            f"(transport={transport}, os={os_mode}, desktop={enable_desktop}, incremental={enforce_incremental})",
            flush=True,
        )
        tunnel_url = ""
        effective_transport = transport
        if transport in ("auto", "cloudflared"):
            print("==> Opening ephemeral HTTPS tunnel (URL & token kept strictly private)...", flush=True)
            try:
                tunnel_proc, tunnel_url = start_cloudflared_tunnel(actual_port, cache_dir=cache_dir)
                state.tunnel_url = tunnel_url.rstrip("/")
                effective_transport = "cloudflared"
            except Exception as exc:
                if transport == "auto":
                    print(
                        f"Warn: cloudflared unavailable ({exc}); falling back to ETag-enabled github-relay.",
                        file=sys.stderr,
                        flush=True,
                    )
                    effective_transport = "github-relay"
                else:
                    raise

        relay_fallback = (transport == "auto") or (effective_transport == "github-relay")
        handshake_base.update(
            {
                "session_id": f"live-{run_id}",
                "run_id": run_id,
                "transport": effective_transport,
                "relay_fallback": relay_fallback,
                "sha": sha,
                "ref": ref,
                "url": tunnel_url,
                "token": bearer if effective_transport == "cloudflared" else "",
                "created_at": int(time.time()),
                "platform": sys.platform,
            }
        )
        handshake = {**handshake_base, **state.pool_metadata()}
        reg_token = _get_registry_token()
        publish_handshake_asset(registry_repo, reg_token, asset_name, handshake)
        print(
            f"==> Published private handshake asset '{asset_name}' to '{registry_repo}' draft release '{SESSION_RELEASE_TAG}'.",
            flush=True,
        )
        print(
            f"==> Session READY (pool_state=idle, worker={worker_repo or '-'}, registry={registry_repo}, "
            f"transport={effective_transport}, relay_fallback={relay_fallback}, idle_timeout={idle_min}m, max_duration={max_min}m).",
            flush=True,
        )
        threading.Thread(
            target=prune_stale_session_assets,
            args=(registry_repo, reg_token),
            kwargs={
                "worker_repo": worker_repo or target_repo,
                "worker_token": token_provider.get_token_for_repo(worker_repo or target_repo)
                if (worker_repo or target_repo)
                else reg_token,
                "shared_registry": shared_registry,
                "current_run_id": run_id,
            },
            daemon=True,
        ).start()

        if relay_fallback:
            run_github_relay_loop(
                state,
                repo=registry_repo,
                token=reg_token,
                run_id=run_id,
                local_port=actual_port,
                bearer=bearer,
                token_getter=_get_registry_token if token_provider.has_app_credentials else None,
            )
        else:
            state.shutdown_event.wait()
        print(f"==> Live-devbox session stopping (reason: {state.shutdown_reason or 'done'}).", flush=True)
    finally:
        if registry_repo and (target_token or token_provider.has_app_credentials):
            cleanup_run_assets(registry_repo, _get_registry_token(), run_id)
            print("==> Cleaned up ephemeral private session assets.", flush=True)
        state.stop_vnc(reason="shutdown")
        state.stop_active_recording()
        state.stop_all_apps()
        server.shutdown()
        server.server_close()
        if tunnel_proc and tunnel_proc.poll() is None:
            tunnel_proc.terminate()
            try:
                tunnel_proc.wait(timeout=5)
            except Exception:
                tunnel_proc.kill()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
