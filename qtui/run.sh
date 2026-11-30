#!/usr/bin/env bash
# Launch the native Qt Quick UI full-screen on the Pi's display via eglfs
# (straight to KMS/DRM — no X, no Wayland, no browser).
#
# Every setting can be overridden from the systemd unit's Environment=.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_DIR}"

export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-eglfs}"
export QT_QPA_EGLFS_INTEGRATION="${QT_QPA_EGLFS_INTEGRATION:-eglfs_kms}"
export QT_QPA_EGLFS_HIDECURSOR="${QT_QPA_EGLFS_HIDECURSOR:-1}"
# Same as Chromium's --force-device-scale-factor=1.50: 1280x720 → 853x480.
export QT_SCALE_FACTOR="${QT_SCALE_FACTOR:-1.5}"
# Same as `xrandr --output DSI-1 --rotate left` (panel is native portrait).
# Rotation happens inside the QML scene; eglfs' own rotation setting
# doesn't apply to Qt Quick.
export NTS_UI_ROTATION="${NTS_UI_ROTATION:-270}"
export NTS_UI_FULLSCREEN=1

# The Pi 4 exposes two DRM devices (v3d for rendering, vc4 for display)
# and their card numbers aren't stable. Point eglfs at whichever card
# owns the DSI connector, unless a config was supplied.
if [ "${QT_QPA_PLATFORM}" = "eglfs" ] && [ -z "${QT_QPA_EGLFS_KMS_CONFIG:-}" ]; then
  card=""
  for c in /sys/class/drm/card*-DSI-*; do
    [ -e "$c" ] || continue
    card="$(basename "$c")"; card="${card%%-*}"
    break
  done
  if [ -n "${card}" ]; then
    cfg="${XDG_RUNTIME_DIR:-/tmp}/nts-pi-player-kms.json"
    printf '{ "device": "/dev/dri/%s", "hwcursor": false }\n' "${card}" > "${cfg}"
    export QT_QPA_EGLFS_KMS_CONFIG="${cfg}"
  fi
fi

PY="python3"
[ -x "${REPO_DIR}/.venv/bin/python" ] && PY="${REPO_DIR}/.venv/bin/python"
exec "${PY}" -m qtui.main
