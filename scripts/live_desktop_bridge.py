#!/usr/bin/env python3
"""Generic interactive desktop control bridge for live-desktop CI sessions.

Architecture & Security Guardrails:
- Listens strictly on 127.0.0.1:<port> with a cryptographically random Bearer token.
- Optionally exposes the local bridge through an ephemeral cloudflared HTTPS quick tunnel.
- NEVER prints the tunnel URL or Bearer token to stdout/stderr (safe on public proxy workers).
- Publishes session handshake metadata ONLY to TARGET_REPO's private draft release
  (`tag_name = "ci-live-sessions"`, `draft = true`) and deletes that asset on exit.
- Enforces both idle timeout and hard max-duration timeout so runners cannot hang indefinitely.
- Strips sensitive CI tokens from all `/exec` and `/app` child process environments.
"""
from __future__ import annotations

import base64
import hmac
import http.server
import json
import os
import re
import secrets
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

SESSION_RELEASE_TAG = "ci-live-sessions"
SESSION_RELEASE_NAME = "CI Live Desktop Sessions (Private Ephemeral Handshakes)"
CLOUDFLARED_WIN_URL = (
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
)
TUNNEL_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
SENSITIVE_ENV_EXACT = {
    "TARGET_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "ACTIONS_RUNTIME_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "LIVE_DESKTOP_TOKEN",
}
SENSITIVE_ENV_PREFIXES = ("AWS_", "R2_", "SCCACHE_S3_", "CLOUDFLARE_")
UA = "ci-worker-live-desktop/1.0"


def build_sanitized_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of os.environ with CI secrets stripped for untrusted child processes."""
    clean: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if ku in SENSITIVE_ENV_EXACT or ku.startswith(SENSITIVE_ENV_PREFIXES):
            continue
        clean[k] = v
    clean["PYTHONUTF8"] = "1"
    if extra_env:
        for k, v in extra_env.items():
            clean[str(k)] = str(v)
    return clean


def redact_sensitive(text: str, *, secrets_to_mask: list[str]) -> str:
    masked = text
    for s in secrets_to_mask:
        if s:
            masked = masked.replace(s, "***REDACTED***")
    return masked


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


def ensure_session_draft_release(repo: str, token: str) -> dict:
    """Find or create the private draft release `ci-live-sessions` in TARGET_REPO."""
    releases = _gh_api(
        "GET",
        f"https://api.github.com/repos/{repo}/releases?per_page=30",
        token,
    ) or []
    for rel in releases:
        if rel.get("tag_name") == SESSION_RELEASE_TAG and rel.get("draft"):
            return rel
    payload = json.dumps(
        {
            "tag_name": SESSION_RELEASE_TAG,
            "name": SESSION_RELEASE_NAME,
            "body": "Private ephemeral live-desktop session handshakes. Assets are auto-deleted on session exit.",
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
    # Remove stale asset with same name if present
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
    upload_url = f"{upload_base}?name={urllib.parse.quote(asset_name)}"
    data = json.dumps(handshake, ensure_ascii=False, indent=2).encode("utf-8")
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
        raise RuntimeError("Desktop screenshot is only supported on Windows runners.")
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
        raise RuntimeError("Window management is only supported on Windows runners.")
    action = str(payload.get("action") or "list").strip().lower()
    hwnd = int(payload.get("hwnd") or 0)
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


def win_burst_screenshot(payload: dict) -> dict:
    """Capture a rapid sequence of desktop/display/window PNG frames for animation/flicker checks."""
    count = min(max(int(payload.get("count") or 5), 1), 15)
    interval_ms = min(max(int(payload.get("interval_ms") or 250), 50), 5000)
    mode = str(payload.get("mode") or "desktop").strip()
    hwnd = int(payload["hwnd"]) if payload.get("hwnd") else None
    x = int(payload["x"]) if payload.get("x") is not None else None
    y = int(payload["y"]) if payload.get("y") is not None else None
    w = int(payload["w"]) if payload.get("w") is not None else None
    h = int(payload["h"]) if payload.get("h") is not None else None

    frames = []
    prev_bytes = None
    for idx in range(count):
        t0 = time.time()
        png = win_capture_screenshot(mode=mode, hwnd=hwnd, x=x, y=y, w=w, h=h)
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


def win_input_action(payload: dict) -> dict:
    if sys.platform != "win32":
        raise RuntimeError("Desktop input simulation is only supported on Windows runners.")
    action = str(payload.get("action") or "").strip().lower()
    x = int(payload.get("x") or 0)
    y = int(payload.get("y") or 0)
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
    ) -> None:
        self.workspace_dir = os.path.abspath(workspace_dir)
        self.bearer_token = bearer_token
        self.idle_timeout_sec = max(5, int(idle_timeout_sec))
        self.max_duration_sec = max(10, int(max_duration_sec))
        self.target_repo = target_repo
        self.target_token = target_token
        self.started_at = time.time()
        self.last_activity_at = self.started_at
        self.shutdown_event = threading.Event()
        self.shutdown_reason = ""
        self.lock = threading.Lock()
        self.apps: dict[str, ManagedApp] = {}
        self.log_dir = tempfile.mkdtemp(prefix="ci_live_apps_")

    def touch(self) -> None:
        with self.lock:
            self.last_activity_at = time.time()

    def request_shutdown(self, reason: str) -> None:
        with self.lock:
            if not self.shutdown_reason:
                self.shutdown_reason = reason
        self.shutdown_event.set()

    def stop_all_apps(self) -> None:
        with self.lock:
            items = list(self.apps.values())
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
        shutil.rmtree(self.log_dir, ignore_errors=True)

    def start_app(self, payload: dict) -> dict:
        cmd = str(payload.get("cmd") or "").strip()
        if not cmd:
            raise ValueError("'cmd' is required to start an app.")
        app_id = str(payload.get("app_id") or f"app-{secrets.token_hex(3)}").strip()
        cwd_rel = str(payload.get("cwd") or "").strip()
        cwd = os.path.abspath(os.path.join(self.workspace_dir, cwd_rel)) if cwd_rel else self.workspace_dir
        extra_env = payload.get("env") if isinstance(payload.get("env"), dict) else None
        env = build_sanitized_env(extra_env)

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

    def run_exec(self, payload: dict) -> dict:
        cmd = str(payload.get("cmd") or "").strip()
        if not cmd:
            raise ValueError("'cmd' is required.")
        timeout = min(max(int(payload.get("timeout_sec") or 120), 1), 900)
        cwd_rel = str(payload.get("cwd") or "").strip()
        cwd = os.path.abspath(os.path.join(self.workspace_dir, cwd_rel)) if cwd_rel else self.workspace_dir
        extra_env = payload.get("env") if isinstance(payload.get("env"), dict) else None
        env = build_sanitized_env(extra_env)

        if sys.platform == "win32":
            shell_exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
            argv = [shell_exe, "-NoProfile", "-Command", cmd]
        else:
            argv = ["bash", "-lc", cmd]

        t0 = time.time()
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return {
            "exit_code": proc.returncode,
            "duration_sec": round(time.time() - t0, 2),
            "stdout": proc.stdout[-32768:],
            "stderr": proc.stderr[-32768:],
        }

    def run_git_sync(self, payload: dict) -> dict:
        """Fetch & checkout a ref/SHA from TARGET_REPO using in-memory TARGET_TOKEN (never saved to disk)."""
        if not self.target_repo or not self.target_token:
            raise RuntimeError("git-sync requires TARGET_REPO and TARGET_TOKEN.")
        ref = str(payload.get("ref") or payload.get("sha") or "").strip()
        if not ref:
            raise ValueError("'ref' or 'sha' is required for git-sync.")
        if not re.fullmatch(r"[A-Za-z0-9._/@-]+", ref):
            raise ValueError(f"Unsafe ref characters: {ref!r}")
        basic = base64.b64encode(f"x-access-token:{self.target_token}".encode("utf-8")).decode("ascii")
        remote_url = f"https://github.com/{self.target_repo}.git"
        env = build_sanitized_env({"GIT_TERMINAL_PROMPT": "0"})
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
            raise RuntimeError(
                redact_sensitive(fetch_proc.stderr, secrets_to_mask=[self.target_token, basic])
            )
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
            ["git", "rev-parse", "HEAD"], cwd=self.workspace_dir, text=True
        ).strip()
        return {"ok": True, "head": head, "ref": ref}

    def status_snapshot(self) -> dict:
        now = time.time()
        with self.lock:
            idle_rem = max(0.0, self.idle_timeout_sec - (now - self.last_activity_at))
            total_rem = max(0.0, self.max_duration_sec - (now - self.started_at))
            apps = [a.to_dict() for a in self.apps.values()]
        head = ""
        try:
            head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=self.workspace_dir, text=True, stderr=subprocess.DEVNULL
            ).strip()
        except Exception:
            pass
        screens = []
        try:
            screens = win_list_screens()
        except Exception:
            pass
        return {
            "ok": True,
            "platform": sys.platform,
            "workspace_dir": self.workspace_dir,
            "head": head,
            "uptime_sec": round(now - self.started_at, 1),
            "idle_remaining_sec": round(idle_rem, 1),
            "total_remaining_sec": round(total_rem, 1),
            "screens": screens,
            "apps": apps,
        }


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(state: BridgeState):
    class LiveDesktopHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            # Suppress raw request logging to avoid leaking query parameters or headers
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
            if length > 2 * 1024 * 1024:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/healthz":
                self._send_json(200, {"ok": True})
                return
            if not self._check_auth():
                return
            try:
                if parsed.path == "/status":
                    self._send_json(200, state.status_snapshot())
                    return
                if parsed.path == "/uia":
                    qs = urllib.parse.parse_qs(parsed.query)
                    hwnd = int(qs["hwnd"][0]) if "hwnd" in qs and qs["hwnd"][0] else None
                    max_depth = int(qs["max_depth"][0]) if "max_depth" in qs and qs["max_depth"][0] else 5
                    max_nodes = int(qs["max_nodes"][0]) if "max_nodes" in qs and qs["max_nodes"][0] else 200
                    self._send_json(200, win_uia_tree(hwnd=hwnd, max_depth=max_depth, max_nodes=max_nodes))
                    return
                if parsed.path == "/screenshot":
                    qs = urllib.parse.parse_qs(parsed.query)
                    mode = (qs.get("mode") or ["desktop"])[0]
                    hwnd = int(qs["hwnd"][0]) if "hwnd" in qs and qs["hwnd"][0] else None
                    x = int(qs["x"][0]) if "x" in qs and qs["x"][0] else None
                    y = int(qs["y"][0]) if "y" in qs and qs["y"][0] else None
                    w = int(qs["w"][0]) if "w" in qs and qs["w"][0] else None
                    h = int(qs["h"][0]) if "h" in qs and qs["h"][0] else None
                    png = win_capture_screenshot(mode=mode, hwnd=hwnd, x=x, y=y, w=w, h=h)
                    self._send_bytes(200, "image/png", png)
                    return
                self._send_json(404, {"ok": False, "error": f"Unknown path: {parsed.path}"})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if not self._check_auth():
                return
            try:
                payload = self._read_json()
                if parsed.path == "/exec":
                    self._send_json(200, state.run_exec(payload))
                    return
                if parsed.path == "/git-sync":
                    self._send_json(200, state.run_git_sync(payload))
                    return
                if parsed.path == "/burst-shot":
                    self._send_json(200, win_burst_screenshot(payload))
                    return
                if parsed.path == "/window":
                    self._send_json(200, win_window_action(payload))
                    return
                if parsed.path == "/input":
                    self._send_json(200, win_input_action(payload))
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
                    self._send_json(200, {"ok": True, "message": "Shutting down live-desktop session."})
                    threading.Thread(
                        target=lambda: (time.sleep(0.2), state.request_shutdown("client_requested")),
                        daemon=True,
                    ).start()
                    return
                self._send_json(404, {"ok": False, "error": f"Unknown path: {parsed.path}"})
            except KeyError as exc:
                self._send_json(404, {"ok": False, "error": str(exc)})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

    return LiveDesktopHandler


def start_cloudflared_tunnel(port: int, *, cache_dir: str | None = None, timeout: int = 45) -> tuple[subprocess.Popen, str]:
    """Start an ephemeral cloudflared quick tunnel and return (proc, https_url) without logging URL."""
    cf_bin = shutil.which("cloudflared")
    if not cf_bin:
        dest_dir = cache_dir or tempfile.gettempdir()
        os.makedirs(dest_dir, exist_ok=True)
        cf_bin = os.path.join(dest_dir, "cloudflared.exe" if sys.platform == "win32" else "cloudflared")
        if not os.path.exists(cf_bin):
            url = CLOUDFLARED_WIN_URL
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as resp, open(cf_bin, "wb") as out:
                shutil.copyfileobj(resp, out)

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
            # Drain remaining output silently in background thread so pipe never blocks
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
    def _watch() -> None:
        while not state.shutdown_event.is_set():
            now = time.time()
            with state.lock:
                idle_elapsed = now - state.last_activity_at
                total_elapsed = now - state.started_at
            if idle_elapsed >= state.idle_timeout_sec:
                state.request_shutdown(f"idle_timeout ({state.idle_timeout_sec}s)")
                return
            if total_elapsed >= state.max_duration_sec:
                state.request_shutdown(f"max_duration ({state.max_duration_sec}s)")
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


def run_github_relay_loop(
    state: "BridgeState",
    *,
    repo: str,
    token: str,
    run_id: str,
    local_port: int,
    bearer: str,
    poll_interval: float = 1.5,
) -> None:
    """Poll TARGET_REPO's private draft release `ci-live-sessions` for cmd-<run_id>-*.json assets."""
    cmd_prefix = f"cmd-{run_id}-"
    release = ensure_session_draft_release(repo, token)
    release_id = release["id"]
    upload_base = str(release.get("upload_url") or "").split("{", 1)[0]

    while not state.shutdown_event.is_set():
        try:
            assets = _gh_api(
                "GET",
                f"https://api.github.com/repos/{repo}/releases/{release_id}/assets?per_page=100",
                token,
                timeout=20,
            ) or []
            cmd_assets = [
                a for a in assets
                if str(a.get("name") or "").startswith(cmd_prefix) and str(a.get("name") or "").endswith(".json")
            ]
            cmd_assets.sort(key=lambda a: a.get("created_at") or "")
            for asset in cmd_assets:
                if state.shutdown_event.is_set():
                    break
                name = str(asset["name"])
                req_id = name[len(cmd_prefix):-len(".json")]
                try:
                    raw_cmd = download_release_asset_bytes(asset["url"], token)
                    cmd_obj = json.loads(raw_cmd.decode("utf-8"))
                finally:
                    delete_handshake_asset(repo, token, int(asset["id"]))

                method = str(cmd_obj.get("method") or "GET").upper()
                path = str(cmd_obj.get("path") or "/status")
                payload = cmd_obj.get("payload")
                timeout_sec = min(max(int(cmd_obj.get("timeout") or 180), 5), 930)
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

                ext = "png" if "image/png" in ct else "json"
                upload_release_asset_bytes(
                    upload_base,
                    token,
                    f"resp-{run_id}-{req_id}.{ext}",
                    resp_bytes,
                    content_type="image/png" if ext == "png" else "application/json",
                )
        except Exception as exc:
            print(f"Warn: github-relay poll error: {exc}", file=sys.stderr, flush=True)
        state.shutdown_event.wait(poll_interval)


def cleanup_run_assets(repo: str, token: str, run_id: str) -> None:
    """Remove all ephemeral session/cmd/resp assets belonging to run_id."""
    try:
        release = ensure_session_draft_release(repo, token)
        release_id = release["id"]
        assets = _gh_api(
            "GET",
            f"https://api.github.com/repos/{repo}/releases/{release_id}/assets?per_page=100",
            token,
            timeout=20,
        ) or []
        prefixes = (f"session-{run_id}.", f"cmd-{run_id}-", f"resp-{run_id}-")
        for a in assets:
            if str(a.get("name") or "").startswith(prefixes):
                delete_handshake_asset(repo, token, int(a["id"]))
    except Exception:
        pass


def main() -> int:
    workspace_dir = os.environ.get("LIVE_DESKTOP_WORKSPACE") or os.getcwd()
    port = int(os.environ.get("LIVE_DESKTOP_PORT") or "8787")
    idle_min = int(os.environ.get("LIVE_DESKTOP_IDLE_MINUTES") or "10")
    max_min = int(os.environ.get("LIVE_DESKTOP_MAX_MINUTES") or "45")
    target_repo = os.environ.get("TARGET_REPO", "").strip()
    target_token = os.environ.get("TARGET_TOKEN", "").strip()
    run_id = os.environ.get("GITHUB_RUN_ID", "local").strip()
    sha = os.environ.get("LIVE_DESKTOP_SHA", "").strip()
    ref = os.environ.get("LIVE_DESKTOP_REF", "").strip()
    cache_dir = os.environ.get("LIVE_DESKTOP_CACHE_DIR") or None

    bearer = secrets.token_urlsafe(32)
    state = BridgeState(
        workspace_dir=workspace_dir,
        bearer_token=bearer,
        idle_timeout_sec=idle_min * 60,
        max_duration_sec=max_min * 60,
        target_repo=target_repo,
        target_token=target_token,
    )

    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state))
    actual_port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    start_watchdog(state)

    transport = (os.environ.get("LIVE_DESKTOP_TRANSPORT") or "github-relay").strip().lower()
    tunnel_proc = None
    asset_id = None
    try:
        if not target_repo or not target_token:
            raise RuntimeError("TARGET_REPO and TARGET_TOKEN are required to publish private session handshake.")

        print(f"==> Live-desktop bridge listening locally on 127.0.0.1:{actual_port} (transport={transport})", flush=True)
        tunnel_url = ""
        if transport == "cloudflared":
            print("==> Opening ephemeral HTTPS tunnel (URL & token kept strictly private)...", flush=True)
            tunnel_proc, tunnel_url = start_cloudflared_tunnel(actual_port, cache_dir=cache_dir)

        asset_name = f"session-{run_id}.json"
        handshake = {
            "session_id": f"live-{run_id}",
            "run_id": run_id,
            "transport": transport,
            "sha": sha,
            "ref": ref,
            "url": tunnel_url,
            "token": bearer if transport == "cloudflared" else "",
            "created_at": int(time.time()),
            "idle_timeout_sec": state.idle_timeout_sec,
            "max_duration_sec": state.max_duration_sec,
            "platform": sys.platform,
        }
        asset_id = publish_handshake_asset(target_repo, target_token, asset_name, handshake)
        print(
            f"==> Published private handshake asset '{asset_name}' to draft release '{SESSION_RELEASE_TAG}'.",
            flush=True,
        )
        print(
            f"==> Session READY (transport={transport}, idle_timeout={idle_min}m, max_duration={max_min}m).",
            flush=True,
        )

        if transport == "github-relay":
            run_github_relay_loop(
                state,
                repo=target_repo,
                token=target_token,
                run_id=run_id,
                local_port=actual_port,
                bearer=bearer,
            )
        else:
            state.shutdown_event.wait()
        print(f"==> Live-desktop session stopping (reason: {state.shutdown_reason or 'done'}).", flush=True)
    finally:
        if target_repo and target_token:
            cleanup_run_assets(target_repo, target_token, run_id)
            print("==> Cleaned up ephemeral private session assets.", flush=True)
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
