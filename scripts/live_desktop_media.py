#!/usr/bin/env python3
"""Media, diagnostic imaging, and Web VNC (RFC 6455) helpers for ci-worker live-desktop.

Provides:
- Cross-platform ffmpeg recording & transcoding command builders (Linux x11grab / Windows gdigrab VDD display2)
- Pillow Before/After comparison collages (`side_by_side`, `tri_diff`) & `/input` trajectory debug overlays
- Lavapipe frame convergence (`wait_stable`) via downscaled grayscale MAE
- Pure-Python RFC 6455 WebSocket-to-TCP bidirectional proxy with 30s Ping keepalive
- VNC backend helpers (`x11vnc` password-file launch, `TightVNC` app-mode & display2 lock, `noVNC` discovery)
"""
from __future__ import annotations

import base64
import hashlib
import io
import math
import os
import select
import shutil
import socket
import struct
import sys
import threading
import time
from typing import Callable

MAX_RECORD_DOWNLOAD_BYTES = 16 * 1024 * 1024  # 16 MiB streaming binary download cap
MAX_RECORD_SIZE_BYTES = 10 * 1024 * 1024      # 10 MiB recommended MP4 target
DEFAULT_RECORD_MAX_SEC = 20
MAX_RECORD_MAX_SEC = 30
DEFAULT_RECORD_FPS = 15
MIN_RECORD_FPS = 5
MAX_RECORD_FPS = 30
STREAM_CHUNK_BYTES = 64 * 1024

DEFAULT_VNC_PORT = 5900
DEFAULT_VNC_LEASE_TTL_SEC = 1200       # 20 minutes default human VNC lease
DEFAULT_VNC_IDLE_TIMEOUT_SEC = 600     # 10 minutes VNC inactivity reclaim
DEFAULT_VNC_OTK_TTL_SEC = 300          # 5 minutes single-use OTK TTL
DEFAULT_VNC_COOKIE_TTL_SEC = 3600      # 1 hour HttpOnly session cookie
VNC_WS_PING_INTERVAL_SEC = 30.0        # Beat Cloudflare 100s WebSocket idle cutoff
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

RECORD_CONTENT_TYPES = {
    "mp4": "video/mp4",
    "webp": "image/webp",
    "gif": "image/gif",
}


# ---------------------------------------------------------------------------
# FFmpeg discovery & command builders
# ---------------------------------------------------------------------------


def find_ffmpeg_binary(cache_dir: str | None = None) -> str:
    """Locate ffmpeg executable across env override, PATH, and desktop cache dirs."""
    env_bin = (os.environ.get("LIVE_DESKTOP_FFMPEG") or "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    candidates: list[str] = []
    if cache_dir:
        candidates.append(os.path.join(cache_dir, "ffmpeg", exe_name))
        candidates.append(os.path.join(cache_dir, exe_name))
    if sys.platform == "win32":
        candidates.append(os.path.join(r"C:\ci-win-desktop-cache", "ffmpeg", "ffmpeg.exe"))
    else:
        candidates.append("/tmp/ci-linux-desktop-cache/ffmpeg/ffmpeg")
        candidates.append(os.path.expanduser("~/.cache/ci-linux-desktop/ffmpeg/ffmpeg"))
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    raise FileNotFoundError(
        "ffmpeg binary not found. Ensure setup_linux_desktop.sh / setup_win_desktop.ps1 "
        "provisioned ffmpeg or set LIVE_DESKTOP_FFMPEG."
    )


def resolve_capture_region(
    mode: str,
    *,
    os_mode: str,
    screens: list[dict] | None = None,
    display: str = "",
    x: int | None = None,
    y: int | None = None,
    w: int | None = None,
    h: int | None = None,
) -> dict:
    """Resolve capture offset/size for Linux x11grab or Windows gdigrab (locking VDD display2)."""
    norm_mode = (mode or "desktop").strip().lower()
    norm_os = (os_mode or ("windows" if sys.platform == "win32" else "linux")).strip().lower()
    screen_list = list(screens or [])

    if norm_mode == "region" or (x is not None and y is not None and w is not None and h is not None):
        if x is None or y is None or w is None or h is None or int(w) <= 0 or int(h) <= 0:
            raise ValueError("Region capture requires valid x, y, w (>0), h (>0).")
        return {
            "mode": "region",
            "offset_x": int(x),
            "offset_y": int(y),
            "width": _make_even(int(w)),
            "height": _make_even(int(h)),
            "display": display or os.environ.get("DISPLAY") or ":99",
            "device": "region",
        }

    if norm_os == "windows":
        chosen = None
        if norm_mode == "display1":
            chosen = next((s for s in screen_list if s.get("primary")), None) or (
                screen_list[0] if screen_list else None
            )
        elif norm_mode in ("display2", "desktop"):
            # Lock onto MttVDD secondary display (\\.\DISPLAY2) by default on Windows 2025
            chosen = next(
                (s for s in screen_list if str(s.get("device") or "").upper().endswith("DISPLAY2")),
                None,
            )
            if chosen is None:
                chosen = next((s for s in screen_list if not s.get("primary")), None)
            if chosen is None and screen_list:
                chosen = screen_list[0]
        elif norm_mode.startswith("display") and norm_mode[7:].isdigit():
            idx = int(norm_mode[7:]) - 1
            if 0 <= idx < len(screen_list):
                chosen = screen_list[idx]
            else:
                raise ValueError(f"Display index out of range: {norm_mode!r} (available: {len(screen_list)})")
        elif norm_mode == "virtual_screen" and screen_list:
            min_x = min(int(s.get("x", 0)) for s in screen_list)
            min_y = min(int(s.get("y", 0)) for s in screen_list)
            max_x = max(int(s.get("x", 0)) + int(s.get("width", 0)) for s in screen_list)
            max_y = max(int(s.get("y", 0)) + int(s.get("height", 0)) for s in screen_list)
            return {
                "mode": "virtual_screen",
                "offset_x": min_x,
                "offset_y": min_y,
                "width": _make_even(max(2, max_x - min_x)),
                "height": _make_even(max(2, max_y - min_y)),
                "display": "desktop",
                "device": "VirtualScreen",
            }
        else:
            chosen = screen_list[0] if screen_list else None

        if chosen is not None:
            return {
                "mode": norm_mode,
                "offset_x": int(chosen.get("x", 0)),
                "offset_y": int(chosen.get("y", 0)),
                "width": _make_even(max(2, int(chosen.get("width", 1920)))),
                "height": _make_even(max(2, int(chosen.get("height", 1080)))),
                "display": "desktop",
                "device": str(chosen.get("device") or r"\\.\DISPLAY2"),
            }
        return {
            "mode": norm_mode,
            "offset_x": 0,
            "offset_y": 0,
            "width": 1920,
            "height": 1080,
            "display": "desktop",
            "device": r"\\.\DISPLAY2",
        }

    # Linux x11grab (:99)
    disp = (display or os.environ.get("DISPLAY") or ":99").strip()
    if screen_list:
        s0 = screen_list[0]
        rw = int(s0.get("width", 1920))
        rh = int(s0.get("height", 1080))
        rx = int(s0.get("x", 0))
        ry = int(s0.get("y", 0))
    else:
        rx, ry, rw, rh = 0, 0, 1920, 1080
    return {
        "mode": norm_mode,
        "offset_x": rx,
        "offset_y": ry,
        "width": _make_even(max(2, rw)),
        "height": _make_even(max(2, rh)),
        "display": disp,
        "device": disp,
    }


def _make_even(val: int) -> int:
    v = max(2, int(val))
    return v if (v % 2 == 0) else (v - 1)


def build_ffmpeg_record_cmd(
    ffmpeg_bin: str,
    out_path: str,
    *,
    os_mode: str,
    region: dict,
    fps: int = DEFAULT_RECORD_FPS,
    max_sec: int = DEFAULT_RECORD_MAX_SEC,
    scale: int | None = None,
    crf: int = 26,
    draw_mouse: bool = True,
) -> list[str]:
    """Build cross-platform ffmpeg H.264 MP4 (yuv420p, +faststart) recording argv."""
    clamped_fps = min(max(int(fps), MIN_RECORD_FPS), MAX_RECORD_FPS)
    clamped_sec = min(max(int(max_sec), 1), MAX_RECORD_MAX_SEC)
    clamped_crf = min(max(int(crf), 18), 38)
    ox = int(region.get("offset_x", 0))
    oy = int(region.get("offset_y", 0))
    w = _make_even(int(region.get("width", 1920)))
    h = _make_even(int(region.get("height", 1080)))
    norm_os = (os_mode or "linux").strip().lower()

    cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "warning"]
    if norm_os == "windows":
        cmd.extend(
            [
                "-f",
                "gdigrab",
                "-framerate",
                str(clamped_fps),
                "-offset_x",
                str(ox),
                "-offset_y",
                str(oy),
                "-video_size",
                f"{w}x{h}",
                "-draw_mouse",
                "1" if draw_mouse else "0",
                "-i",
                "desktop",
            ]
        )
    else:
        disp = str(region.get("display") or os.environ.get("DISPLAY") or ":99").strip()
        if "." not in disp:
            disp_input = f"{disp}.0+{ox},{oy}"
        else:
            disp_input = f"{disp}+{ox},{oy}"
        cmd.extend(
            [
                "-f",
                "x11grab",
                "-framerate",
                str(clamped_fps),
                "-video_size",
                f"{w}x{h}",
                "-draw_mouse",
                "1" if draw_mouse else "0",
                "-i",
                disp_input,
            ]
        )

    cmd.extend(["-t", str(clamped_sec)])
    if scale is not None and int(scale) > 0:
        target_w = _make_even(min(max(int(scale), 320), 3840))
        cmd.extend(["-vf", f"scale={target_w}:-2:flags=lanczos"])

    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            str(clamped_crf),
            "-threads",
            "2",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            out_path,
        ]
    )
    return cmd


def build_ffmpeg_transcode_cmd(
    ffmpeg_bin: str,
    src_mp4: str,
    dst_path: str,
    *,
    fmt: str,
    fps: int = 10,
    scale: int | None = None,
) -> list[str]:
    """Build offline transcoding argv from MP4 to animated WebP or 2-pass palette GIF."""
    norm_fmt = (fmt or "mp4").strip().lower()
    clamped_fps = min(max(int(fps), 4), 24)
    if norm_fmt == "webp":
        target_w = _make_even(scale or 1280)
        return [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-i",
            src_mp4,
            "-vf",
            f"fps={clamped_fps},scale={target_w}:-2:flags=lanczos",
            "-vcodec",
            "libwebp",
            "-lossless",
            "0",
            "-compression_level",
            "4",
            "-q:v",
            "75",
            "-loop",
            "0",
            dst_path,
        ]
    if norm_fmt == "gif":
        target_w = _make_even(scale or 960)
        return [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-i",
            src_mp4,
            "-vf",
            (
                f"fps={clamped_fps},scale={target_w}:-2:flags=lanczos,"
                "split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse"
            ),
            dst_path,
        ]
    raise ValueError(f"Unsupported transcode format: {fmt!r} (expected 'webp' or 'gif')")


# ---------------------------------------------------------------------------
# Pillow Before/After Collage, Trajectory Debug Overlay & Frame Convergence
# ---------------------------------------------------------------------------


def _import_pillow():
    try:
        from PIL import Image, ImageChops, ImageDraw, ImageFont
    except ImportError as exc:
        raise RuntimeError(
            "Pillow is required for collage/overlay/wait_stable operations. "
            "Install via 'pip install --only-binary=:all: pillow'."
        ) from exc
    return Image, ImageChops, ImageDraw, ImageFont


def render_debug_overlay(
    png_bytes: bytes,
    *,
    input_events: list[dict] | None = None,
    boxes: list[dict] | None = None,
) -> bytes:
    """Draw click crosshairs, numbered markers, drag vectors, and optional UIA boxes onto a PNG."""
    Image, _, ImageDraw, ImageFont = _import_pillow()
    base = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()

    # Optional UIA / window bounding boxes
    for box in boxes or []:
        if not isinstance(box, dict):
            continue
        if all(k in box for k in ("left", "top", "right", "bottom")):
            x0, y0, x1, y1 = int(box["left"]), int(box["top"]), int(box["right"]), int(box["bottom"])
        else:
            x0 = int(box.get("x", 0))
            y0 = int(box.get("y", 0))
            x1 = x0 + max(1, int(box.get("w", box.get("width", 0))))
            y1 = y0 + max(1, int(box.get("h", box.get("height", 0))))
        draw.rectangle([x0, y0, x1, y1], fill=(0, 220, 100, 32), outline=(0, 220, 100, 220), width=2)
        label = str(box.get("label") or box.get("name") or "").strip()
        if label:
            draw.rectangle([x0, max(0, y0 - 14), x0 + min(260, len(label) * 7 + 8), y0], fill=(0, 120, 50, 210))
            draw.text((x0 + 4, max(0, y0 - 13)), label[:36], fill=(255, 255, 255, 255), font=font)

    # /input trajectory markers
    for idx, ev in enumerate(input_events or [], start=1):
        if not isinstance(ev, dict):
            continue
        action = str(ev.get("action") or "").strip().lower()
        if action not in ("click", "double_click", "right_click", "drag", "wheel", "move"):
            continue
        x = int(ev.get("x", 0))
        y = int(ev.get("y", 0))
        if action == "drag" and ev.get("to_x") is not None and ev.get("to_y") is not None:
            tx = int(ev["to_x"])
            ty = int(ev["to_y"])
            # Dashed vector line
            dist = math.hypot(tx - x, ty - y)
            steps = max(1, int(dist // 10))
            for s in range(0, steps, 2):
                t0 = s / steps
                t1 = min(1.0, (s + 1) / steps)
                sx0, sy0 = x + (tx - x) * t0, y + (ty - y) * t0
                sx1, sy1 = x + (tx - x) * t1, y + (ty - y) * t1
                draw.line([(sx0, sy0), (sx1, sy1)], fill=(255, 165, 0, 235), width=3)
            # Arrowhead
            ang = math.atan2(ty - y, tx - x)
            head_len = 12
            for da in (2.6, -2.6):
                ax = tx + head_len * math.cos(ang + da)
                ay = ty + head_len * math.sin(ang + da)
                draw.line([(tx, ty), (ax, ay)], fill=(255, 120, 0, 245), width=3)
            draw.ellipse([x - 7, y - 7, x + 7, y + 7], fill=(255, 165, 0, 180), outline=(255, 255, 255, 255), width=2)
            draw.ellipse([tx - 9, ty - 9, tx + 9, ty + 9], outline=(255, 90, 0, 255), width=3)
            tag = f"#{idx} drag({x},{y}->{tx},{ty})"
            draw.rectangle([x + 10, max(0, y - 16), x + 10 + len(tag) * 6 + 8, y], fill=(40, 24, 0, 210))
            draw.text((x + 14, max(0, y - 14)), tag, fill=(255, 225, 150, 255), font=font)
        else:
            color = (235, 50, 60, 235) if "click" in action else (70, 170, 255, 220)
            r = 12 if "click" in action else 8
            draw.ellipse([x - r, y - r, x + r, y + r], fill=(color[0], color[1], color[2], 64), outline=color, width=3)
            draw.line([(x - r - 6, y), (x + r + 6, y)], fill=color, width=2)
            draw.line([(x, y - r - 6), (x, y + r + 6)], fill=color, width=2)
            tag = f"#{idx} {action}({x},{y})"
            draw.rectangle([x + r + 4, max(0, y - 14), x + r + 4 + len(tag) * 6 + 8, y + 2], fill=(20, 20, 28, 210))
            draw.text((x + r + 8, max(0, y - 12)), tag, fill=(255, 255, 255, 255), font=font)

    composed = Image.alpha_composite(base, overlay).convert("RGB")
    buf = io.BytesIO()
    composed.save(buf, format="PNG")
    return buf.getvalue()


def compose_compare_collage(
    before_png: bytes,
    after_png: bytes,
    *,
    mode: str = "side_by_side",
    title: str = "",
    before_label: str = "Before",
    after_label: str = "After",
    input_events: list[dict] | None = None,
    boxes: list[dict] | None = None,
) -> dict:
    """Compose Before/After side_by_side or tri_diff (Before|After|Diff Heatmap) PNG collage."""
    norm_mode = (mode or "side_by_side").strip().lower()
    if norm_mode not in ("side_by_side", "tri_diff"):
        raise ValueError(f"Unsupported compare_collage mode: {mode!r} (expected 'side_by_side' or 'tri_diff')")

    Image, ImageChops, ImageDraw, ImageFont = _import_pillow()
    img_before = Image.open(io.BytesIO(before_png)).convert("RGB")
    img_after_raw = Image.open(io.BytesIO(after_png)).convert("RGB")

    # Align dimensions for pixel diffing
    target_w = max(img_before.width, img_after_raw.width)
    target_h = max(img_before.height, img_after_raw.height)
    if img_before.size != (target_w, target_h):
        padded = Image.new("RGB", (target_w, target_h), (18, 18, 22))
        padded.paste(img_before, (0, 0))
        img_before = padded
    if img_after_raw.size != (target_w, target_h):
        padded = Image.new("RGB", (target_w, target_h), (18, 18, 22))
        padded.paste(img_after_raw, (0, 0))
        img_after_raw = padded

    # Compute diff metrics on raw (pre-overlay) images so overlay doesn't pollute diff stats
    diff_rgb = ImageChops.difference(img_before, img_after_raw)
    diff_gray = diff_rgb.convert("L")
    hist = diff_gray.histogram()
    total_pixels = max(1, target_w * target_h)
    changed_pixels = sum(hist[9:])  # pixel delta > 8
    changed_ratio = changed_pixels / float(total_pixels)
    mean_abs_diff = sum(val * count for val, count in enumerate(hist)) / float(total_pixels)

    # Optionally render trajectory / UIA overlay onto After panel
    if input_events or boxes:
        after_buf = io.BytesIO()
        img_after_raw.save(after_buf, format="PNG")
        overlaid_bytes = render_debug_overlay(after_buf.getvalue(), input_events=input_events, boxes=boxes)
        img_after = Image.open(io.BytesIO(overlaid_bytes)).convert("RGB")
    else:
        img_after = img_after_raw

    panels: list[tuple[str, object]] = [
        (before_label or "Before", img_before),
        (after_label or "After", img_after),
    ]
    if norm_mode == "tri_diff":
        # Highlight changed pixels in vivid magenta blended over dimmed After image
        dimmed = img_after_raw.point(lambda p: int(p * 0.45))
        magenta = Image.new("RGB", (target_w, target_h), (255, 0, 180))
        mask = diff_gray.point(lambda p: 220 if p > 8 else 0)
        heatmap = Image.composite(magenta, dimmed, mask)
        panels.append((f"Diff Heatmap ({changed_ratio * 100:.2f}% changed)", heatmap))

    header_h = 34
    subbar_h = 24
    gap = 6
    canvas_w = target_w * len(panels) + gap * (len(panels) - 1)
    canvas_h = header_h + subbar_h + target_h
    canvas = Image.new("RGB", (canvas_w, canvas_h), (24, 26, 32))
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()

    ts_str = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    banner = title.strip() or f"Visual Compare ({norm_mode})"
    banner_full = f"{banner}  |  changed={changed_ratio * 100:.2f}%  mae={mean_abs_diff:.2f}  |  {ts_str}"
    draw.rectangle([0, 0, canvas_w, header_h], fill=(16, 18, 24))
    draw.text((12, 10), banner_full, fill=(235, 240, 248), font=font)

    for idx, (label, panel_img) in enumerate(panels):
        px = idx * (target_w + gap)
        draw.rectangle([px, header_h, px + target_w, header_h + subbar_h], fill=(36, 40, 50))
        draw.text((px + 10, header_h + 6), label, fill=(210, 220, 235), font=font)
        canvas.paste(panel_img, (px, header_h + subbar_h))

    out_buf = io.BytesIO()
    canvas.save(out_buf, format="PNG")
    out_bytes = out_buf.getvalue()
    return {
        "ok": True,
        "mode": norm_mode,
        "width": canvas_w,
        "height": canvas_h,
        "changed_pixel_ratio": round(changed_ratio, 6),
        "mean_abs_diff": round(mean_abs_diff, 4),
        "bytes": len(out_bytes),
        "png_b64": base64.b64encode(out_bytes).decode("ascii"),
    }


def compute_frame_mae(png_a: bytes, png_b: bytes, *, thumb_size: tuple[int, int] = (480, 270)) -> float:
    """Compute Mean Absolute Error between two PNG frames on a downscaled grayscale thumbnail."""
    if png_a == png_b:
        return 0.0
    try:
        Image, ImageChops, _, _ = _import_pillow()
    except RuntimeError:
        return 255.0
    im_a = Image.open(io.BytesIO(png_a)).convert("L").resize(thumb_size)
    im_b = Image.open(io.BytesIO(png_b)).convert("L").resize(thumb_size)
    diff = ImageChops.difference(im_a, im_b)
    hist = diff.histogram()
    total = max(1, thumb_size[0] * thumb_size[1])
    return sum(val * count for val, count in enumerate(hist)) / float(total)


def desktop_wait_stable(
    capture_fn: Callable[[], bytes],
    *,
    poll_ms: int = 200,
    stable_ms: int = 500,
    max_wait_ms: int = 8000,
    mae_threshold: float = 0.5,
    thumb_size: tuple[int, int] = (480, 270),
    include_png: bool = True,
) -> dict:
    """Wait until consecutive desktop frames converge below mae_threshold for stable_ms."""
    poll_s = min(max(int(poll_ms), 50), 2000) / 1000.0
    stable_s = min(max(int(stable_ms), 100), 10000) / 1000.0
    max_wait_s = min(max(int(max_wait_ms), 200), 30000) / 1000.0
    thresh = max(0.0, float(mae_threshold))

    t_start = time.monotonic()
    prev_png: bytes | None = None
    last_png = b""
    stable_since: float | None = None
    last_mae: float | None = None
    frames = 0
    converged = False

    while True:
        t_iter = time.monotonic()
        last_png = capture_fn()
        frames += 1
        now = time.monotonic()
        if prev_png is not None:
            last_mae = compute_frame_mae(prev_png, last_png, thumb_size=thumb_size)
            if last_mae <= thresh:
                if stable_since is None:
                    stable_since = now
                if (now - stable_since) >= stable_s:
                    converged = True
                    break
            else:
                stable_since = None
        prev_png = last_png

        if (now - t_start) >= max_wait_s:
            break
        remaining = max_wait_s - (now - t_start)
        sleep_s = min(remaining, max(0.0, poll_s - (now - t_iter)))
        if sleep_s > 0:
            time.sleep(sleep_s)

    elapsed_ms = int((time.monotonic() - t_start) * 1000)
    res: dict = {
        "ok": True,
        "converged": converged,
        "frames": frames,
        "elapsed_ms": elapsed_ms,
        "last_mae": round(last_mae, 4) if last_mae is not None else None,
        "mae_threshold": thresh,
        "stable_ms": int(stable_s * 1000),
        "bytes": len(last_png),
    }
    if include_png and last_png:
        res["png_b64"] = base64.b64encode(last_png).decode("ascii")
    return res


# ---------------------------------------------------------------------------
# Web VNC backend helpers (x11vnc / TightVNC / noVNC) & RFC 6455 WS Proxy
# ---------------------------------------------------------------------------


def find_novnc_dir(cache_dir: str | None = None) -> str:
    """Locate noVNC static web directory containing vnc.html."""
    candidates: list[str] = []
    env_dir = (os.environ.get("LIVE_DESKTOP_NOVNC_DIR") or "").strip()
    if env_dir:
        candidates.append(env_dir)
    if cache_dir:
        candidates.append(os.path.join(cache_dir, "novnc"))
    if sys.platform == "win32":
        candidates.append(r"C:\ci-win-desktop-cache\novnc")
    else:
        candidates.extend(
            [
                "/usr/share/novnc",
                "/tmp/ci-linux-desktop-cache/novnc",
                os.path.expanduser("~/.cache/ci-linux-desktop/novnc"),
            ]
        )
    for cand in candidates:
        if os.path.isdir(cand) and os.path.isfile(os.path.join(cand, "vnc.html")):
            return cand
    return ""


def find_tvnserver_binary(cache_dir: str | None = None) -> str:
    """Locate TightVNC tvnserver.exe on Windows."""
    env_bin = (os.environ.get("LIVE_DESKTOP_TVNSERVER") or "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    on_path = shutil.which("tvnserver.exe") or shutil.which("tvnserver")
    if on_path:
        return on_path
    candidates = [
        r"C:\Program Files\TightVNC\tvnserver.exe",
        r"C:\Program Files (x86)\TightVNC\tvnserver.exe",
    ]
    if cache_dir:
        candidates.append(os.path.join(cache_dir, "tightvnc", "tvnserver.exe"))
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return ""


def build_x11vnc_cmd(
    *,
    display: str = ":99",
    rfb_port: int = DEFAULT_VNC_PORT,
    passwd_file: str,
    x11vnc_bin: str = "x11vnc",
) -> list[str]:
    """Build non-invasive x11vnc argv bound strictly to 127.0.0.1 with 0600 password file."""
    if not passwd_file:
        raise ValueError("passwd_file is required for x11vnc (never pass plaintext password on CLI).")
    return [
        x11vnc_bin,
        "-display",
        display,
        "-localhost",
        "-rfbport",
        str(int(rfb_port)),
        "-passwdfile",
        passwd_file,
        "-forever",
        "-shared",
        "-noxdamage",
        "-ncache",
        "0",
        "-q",
    ]


def build_tightvnc_share_cmd(
    tvnserver_bin: str,
    *,
    display: str = "display2",
    region: dict | None = None,
) -> list[str]:
    """Build TightVNC -controlapp argv to lock onto VDD secondary display (display2 or rect)."""
    norm_disp = (display or "display2").strip().lower()
    if norm_disp == "region" and region:
        w = int(region.get("width", 1920))
        h = int(region.get("height", 1080))
        ox = int(region.get("offset_x", 0))
        oy = int(region.get("offset_y", 0))
        sign_x = "+" if ox >= 0 else ""
        sign_y = "+" if oy >= 0 else ""
        return [tvnserver_bin, "-controlapp", "-sharerect", f"{w}x{h}{sign_x}{ox}{sign_y}{oy}"]
    disp_num = "2"
    if norm_disp.startswith("display") and norm_disp[7:].isdigit():
        disp_num = norm_disp[7:]
    return [tvnserver_bin, "-controlapp", "-sharedisplay", disp_num]


def compute_ws_accept(sec_websocket_key: str) -> str:
    """Compute RFC 6455 Sec-WebSocket-Accept header value."""
    digest = hashlib.sha1((sec_websocket_key.strip() + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_ws_frame(payload: bytes, *, opcode: int = 0x2, fin: bool = True) -> bytes:
    """Encode an unmasked server-to-client RFC 6455 WebSocket frame."""
    first = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    if length < 126:
        header = struct.pack("!BB", first, length)
    elif length < 65536:
        header = struct.pack("!BBH", first, 126, length)
    else:
        header = struct.pack("!BBQ", first, 127, length)
    return header + payload


def decode_ws_frames(buf: bytearray) -> list[tuple[int, bytes]]:
    """Incrementally decode RFC 6455 frames from buf, mutating buf in place."""
    frames: list[tuple[int, bytes]] = []
    while True:
        if len(buf) < 2:
            break
        b0, b1 = buf[0], buf[1]
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        offset = 2
        if length == 126:
            if len(buf) < 4:
                break
            length = struct.unpack("!H", buf[2:4])[0]
            offset = 4
        elif length == 127:
            if len(buf) < 10:
                break
            length = struct.unpack("!Q", buf[2:10])[0]
            offset = 10
        mask_len = 4 if masked else 0
        total_len = offset + mask_len + length
        if len(buf) < total_len:
            break
        if masked:
            mask_key = buf[offset : offset + 4]
            raw = bytearray(buf[offset + 4 : total_len])
            for i in range(length):
                raw[i] ^= mask_key[i & 3]
            payload = bytes(raw)
        else:
            payload = bytes(buf[offset:total_len])
        del buf[:total_len]
        frames.append((opcode, payload))
    return frames


def bridge_websocket_to_tcp(
    client_sock: socket.socket,
    vnc_host: str,
    vnc_port: int,
    *,
    stop_event: threading.Event | None = None,
    on_client_activity: Callable[[], None] | None = None,
    ping_interval_sec: float = VNC_WS_PING_INTERVAL_SEC,
    activity_throttle_sec: float = 30.0,
) -> None:
    """Bidirectional RFC 6455 WebSocket <-> local TCP VNC bridge with 30s Ping keepalive."""
    vnc_sock = socket.create_connection((vnc_host, int(vnc_port)), timeout=10)
    vnc_sock.setblocking(False)
    client_sock.setblocking(False)
    ws_buf = bytearray()
    last_ping = time.monotonic()
    last_activity_report = 0.0
    try:
        while stop_event is None or not stop_event.is_set():
            now = time.monotonic()
            if (now - last_ping) >= ping_interval_sec:
                try:
                    client_sock.sendall(encode_ws_frame(b"", opcode=0x9))
                except OSError:
                    break
                last_ping = now

            try:
                readable, _, exceptional = select.select(
                    [client_sock, vnc_sock], [], [client_sock, vnc_sock], 1.0
                )
            except (OSError, ValueError):
                break
            if exceptional:
                break

            if client_sock in readable:
                try:
                    chunk = client_sock.recv(65536)
                except BlockingIOError:
                    chunk = None
                except OSError:
                    break
                if chunk == b"":
                    break
                if chunk:
                    ws_buf.extend(chunk)
                    for opcode, payload in decode_ws_frames(ws_buf):
                        if opcode == 0x8:  # Close
                            try:
                                client_sock.sendall(encode_ws_frame(b"", opcode=0x8))
                            except OSError:
                                pass
                            return
                        if opcode == 0x9:  # Ping -> Pong
                            try:
                                client_sock.sendall(encode_ws_frame(payload, opcode=0xA))
                            except OSError:
                                return
                        elif opcode == 0xA:  # Pong
                            continue
                        elif opcode in (0x0, 0x1, 0x2):  # Continuation / Text / Binary
                            if payload:
                                try:
                                    vnc_sock.sendall(payload)
                                except OSError:
                                    return
                                if on_client_activity is not None:
                                    t_now = time.monotonic()
                                    if (t_now - last_activity_report) >= activity_throttle_sec:
                                        last_activity_report = t_now
                                        try:
                                            on_client_activity()
                                        except Exception:
                                            pass

            if vnc_sock in readable:
                try:
                    data = vnc_sock.recv(65536)
                except BlockingIOError:
                    data = None
                except OSError:
                    break
                if data == b"":
                    try:
                        client_sock.sendall(encode_ws_frame(b"", opcode=0x8))
                    except OSError:
                        pass
                    break
                if data:
                    try:
                        client_sock.sendall(encode_ws_frame(data, opcode=0x2))
                    except OSError:
                        break
    finally:
        try:
            vnc_sock.close()
        except Exception:
            pass
