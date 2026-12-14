#!/usr/bin/env bash
# Provision a 1920x1080 interactive Linux desktop on GitHub-hosted Ubuntu runners:
# - Virtual display framebuffer (Xvfb :99 1920x1080x24)
# - Lightweight window manager (openbox)
# - Linux native software Vulkan 1.3 (Mesa Lavapipe via mesa-vulkan-drivers)
# - X11 automation & capture toolkit (xdotool, wmctrl, scrot, x11-utils)
# - Automatic screen recording & collage toolkit (ffmpeg, python3-pil/Pillow)
# - On-demand Web VNC backend & static frontend (x11vnc, novnc, python3-websockify)
# - Reserved extension hook for Wayland display backend (DESKTOP_BACKEND=wayland)
#
# Skipped completely by workflow when enable_desktop=false.
set -euo pipefail

DISPLAY_NUM="${LIVE_DESKTOP_DISPLAY:-:99}"
SCREEN_RES="${LIVE_DESKTOP_RESOLUTION:-1920x1080x24}"
BACKEND="${LIVE_DESKTOP_BACKEND:-x11}"
ENABLE_LAVAPIPE="${ENABLE_LAVAPIPE:-true}"
LINUX_CACHE_DIR="${LIVE_DESKTOP_CACHE_DIR:-/tmp/ci-linux-desktop-cache}"

echo "==> Provisioning Linux interactive desktop (backend=${BACKEND}, display=${DISPLAY_NUM}, res=${SCREEN_RES}, lavapipe=${ENABLE_LAVAPIPE})"

if [[ "${BACKEND}" == "wayland" ]]; then
  echo "==> Wayland display backend extension hook selected."
  echo "    Installing base Mesa Lavapipe & compositor prerequisites if available..."
  PKGS=(weston xwayland libasound2-dev pkg-config)
  if [[ "${ENABLE_LAVAPIPE}" == "true" ]]; then
    PKGS+=(mesa-vulkan-drivers vulkan-tools)
  fi
  APT_LOG="$(mktemp)"
  if ! (sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends -o Dpkg::Use-Pty=0 "${PKGS[@]}") >"$APT_LOG" 2>&1; then
    cat "$APT_LOG" >&2
    rm -f "$APT_LOG"
    exit 1
  fi
  rm -f "$APT_LOG"
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/xdg-runtime-live-desktop}"
  mkdir -p "${XDG_RUNTIME_DIR}"
  chmod 700 "${XDG_RUNTIME_DIR}"
  if [[ -n "${GITHUB_ENV:-}" ]]; then
    echo "LIVE_DESKTOP_BACKEND=wayland" >> "${GITHUB_ENV}"
    echo "XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR}" >> "${GITHUB_ENV}"
    echo "LIBGL_ALWAYS_SOFTWARE=1" >> "${GITHUB_ENV}"
  fi
  echo "==> Wayland extension hook provisioned (compositor launch delegated to session)."
  exit 0
fi

if [[ "${BACKEND}" != "x11" ]]; then
  echo "Error: unsupported LIVE_DESKTOP_BACKEND='${BACKEND}' (expected 'x11' or 'wayland')" >&2
  exit 1
fi

CACHED_FFMPEG="${LINUX_CACHE_DIR}/ffmpeg/ffmpeg"
PKGS=(xvfb openbox xdotool wmctrl scrot x11-utils dbus-x11 x11vnc novnc python3-websockify python3-pil libasound2-dev pkg-config)
if [[ ! -x "${CACHED_FFMPEG}" ]] && ! command -v ffmpeg >/dev/null 2>&1; then
  PKGS+=(ffmpeg)
fi
if [[ "${ENABLE_LAVAPIPE}" == "true" ]]; then
  PKGS+=(mesa-vulkan-drivers vulkan-tools)
fi
APT_LOG="$(mktemp)"
if ! (sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends -o Dpkg::Use-Pty=0 "${PKGS[@]}") >"$APT_LOG" 2>&1; then
  cat "$APT_LOG" >&2
  rm -f "$APT_LOG"
  exit 1
fi
rm -f "$APT_LOG"

# Verify Pillow is importable in default python3 (fallback to wheel install if needed)
if ! python3 -c "import PIL" >/dev/null 2>&1; then
  python3 -m pip install --quiet --only-binary=:all: pillow || true
fi

FFMPEG_BIN=""
if [[ -x "${CACHED_FFMPEG}" ]]; then
  FFMPEG_BIN="${CACHED_FFMPEG}"
elif command -v ffmpeg >/dev/null 2>&1; then
  FFMPEG_BIN="$(command -v ffmpeg)"
fi

NOVNC_DIR=""
if [[ -f /usr/share/novnc/vnc.html ]]; then
  NOVNC_DIR="/usr/share/novnc"
fi

# Start Xvfb if not already running on DISPLAY_NUM
LOCK_FILE="/tmp/.X${DISPLAY_NUM#:}-lock"
if [[ ! -f "${LOCK_FILE}" ]]; then
  Xvfb "${DISPLAY_NUM}" -screen 0 "${SCREEN_RES}" -ac +extension GLX +render -noreset >/tmp/xvfb.log 2>&1 &
  XVFB_PID=$!
  echo "==> Started Xvfb (pid=${XVFB_PID}) on ${DISPLAY_NUM}"
  for _ in $(seq 1 40); do
    if DISPLAY="${DISPLAY_NUM}" xdpyinfo >/dev/null 2>&1; then
      break
    fi
    sleep 0.25
  done
  if ! DISPLAY="${DISPLAY_NUM}" xdpyinfo >/dev/null 2>&1; then
    echo "Error: Xvfb failed to become ready on ${DISPLAY_NUM}" >&2
    cat /tmp/xvfb.log >&2 || true
    exit 1
  fi
fi

# Start openbox window manager on DISPLAY_NUM
if ! pgrep -x openbox >/dev/null 2>&1; then
  DISPLAY="${DISPLAY_NUM}" openbox >/tmp/openbox.log 2>&1 &
  OPENBOX_PID=$!
  echo "==> Started openbox (pid=${OPENBOX_PID}) on ${DISPLAY_NUM}"
  sleep 0.5
fi

# Locate Mesa Lavapipe Vulkan ICD
LVP_ICD=""
if [[ "${ENABLE_LAVAPIPE}" == "true" ]]; then
  for candidate in \
    /usr/share/vulkan/icd.d/lvp_icd.x86_64.json \
    /usr/share/vulkan/icd.d/lvp_icd.*.json \
    /usr/share/vulkan/icd.d/lvp_icd.json; do
    if [[ -f "${candidate}" ]]; then
      LVP_ICD="${candidate}"
      break
    fi
  done
  if [[ -n "${LVP_ICD}" ]]; then
    echo "==> Detected Mesa Lavapipe ICD: ${LVP_ICD}"
  else
    echo "Warn: mesa-vulkan-drivers installed but lvp_icd*.json not found under /usr/share/vulkan/icd.d" >&2
  fi
fi

if [[ -n "${GITHUB_ENV:-}" ]]; then
  {
    echo "DISPLAY=${DISPLAY_NUM}"
    echo "LIVE_DESKTOP_BACKEND=x11"
    echo "LIBGL_ALWAYS_SOFTWARE=1"
    if [[ -n "${LVP_ICD}" ]]; then
      echo "VK_ICD_FILENAMES=${LVP_ICD}"
      echo "VK_DRIVER_FILES=${LVP_ICD}"
    fi
    if [[ -n "${FFMPEG_BIN}" ]]; then
      echo "LIVE_DESKTOP_FFMPEG=${FFMPEG_BIN}"
    fi
    if [[ -n "${NOVNC_DIR}" ]]; then
      echo "LIVE_DESKTOP_NOVNC_DIR=${NOVNC_DIR}"
    fi
  } >> "${GITHUB_ENV}"
fi

echo "==> Linux interactive desktop READY on DISPLAY=${DISPLAY_NUM} (${SCREEN_RES}, ffmpeg=${FFMPEG_BIN:-none}, novnc=${NOVNC_DIR:-none})"
