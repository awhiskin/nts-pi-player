#!/usr/bin/env bash
# Switch the Pi's display from the Chromium kiosk to the native Qt Quick UI
# (qtui/). Run after scripts/setup.sh — the backend service is unchanged
# and still required. Idempotent: safe to re-run.
#
# To go back to Chromium:
#   sudo systemctl disable --now nts-pi-player-ui
#   sudo raspi-config nonint do_boot_behaviour B2 && sudo reboot

set -euo pipefail

c_red()   { printf '\033[1;31m%s\033[0m\n' "$*"; }
c_green() { printf '\033[1;32m%s\033[0m\n' "$*"; }
c_blue()  { printf '\033[1;34m%s\033[0m\n' "$*"; }
step() { c_blue "==> $*"; }
ok()   { c_green "    ✓ $*"; }
die()  { c_red "ERROR: $*" >&2; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_DIR}"

[ "$(id -u)" -eq 0 ] && die "Run this as your normal user, not root. The script calls sudo where needed."
[ -f "${REPO_DIR}/qtui/main.py" ] || die "Can't find qtui/main.py. Run from a clone of nts-pi-player."
systemctl cat nts-pi-player.service >/dev/null 2>&1 \
  || die "Backend service not installed. Run ./scripts/setup.sh first."

# PySide6 is packaged from Debian 13 (trixie). Bookworm only has PySide2.
. /etc/os-release
case "${VERSION_CODENAME:-}" in
  bookworm|bullseye|buster)
    die "Raspberry Pi OS ${VERSION_CODENAME} has no PySide6 packages. Use a Trixie-based image (Raspberry Pi OS released Oct 2025 or later)."
    ;;
esac

step "Caching sudo credentials (you may be prompted once)"
sudo -v

# --- 1. apt packages ---------------------------------------------------------

step "Installing Qt 6 / PySide6 packages"
sudo apt update
sudo apt install -y \
  python3-pyside6.qtcore python3-pyside6.qtgui python3-pyside6.qtnetwork \
  python3-pyside6.qtqml python3-pyside6.qtquick \
  qml6-module-qtqml qml6-module-qtqml-models qml6-module-qtqml-workerscript \
  qml6-module-qtquick qml6-module-qtquick-window \
  qml6-module-qtquick-controls qml6-module-qtquick-templates \
  qml6-module-qtwebsockets \
  qt6-qpa-plugins \
  fonts-inter
ok "packages installed"

step "Checking the Qt install"
python3 -c "import PySide6.QtQuick, PySide6.QtNetwork" || die "PySide6 import failed"
if ! find /usr/lib -name 'libqeglfs-kms-integration.so' 2>/dev/null | grep -q .; then
  c_red "    ! eglfs KMS integration plugin not found. The UI may not start under eglfs;"
  c_red "      check 'apt-file search libqeglfs-kms-integration.so' for the package name."
else
  ok "eglfs KMS plugin present"
fi

# --- 2. stop the X/Chromium path from starting --------------------------------

step "Switching boot to console without autologin (stops the startx/Chromium hook)"
sudo raspi-config nonint do_boot_behaviour B1
ok "boot behaviour set to B1"

# --- 3. systemd unit for the UI ----------------------------------------------

step "Installing nts-pi-player-ui.service"
USER_NAME="$(whoami)"
sudo tee /etc/systemd/system/nts-pi-player-ui.service >/dev/null <<EOF
[Unit]
Description=NTS Pi Player UI (Qt Quick on eglfs)
After=nts-pi-player.service systemd-user-sessions.service
Wants=nts-pi-player.service

[Service]
Type=simple
User=${USER_NAME}
SupplementaryGroups=video render input
WorkingDirectory=${REPO_DIR}
RuntimeDirectory=nts-pi-player-ui
RuntimeDirectoryMode=0700
Environment=XDG_RUNTIME_DIR=/run/nts-pi-player-ui
# Overrides — see qtui/run.sh for defaults:
# Environment=NTS_UI_ROTATION=270
# Environment=QT_SCALE_FACTOR=1.5
# Keep the panel dark until the UI connects; the backend fades it up.
ExecStartPre=-/bin/sh -c 'echo 0 > /sys/class/backlight/10-0045/brightness'
ExecStart=${REPO_DIR}/qtui/run.sh
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable nts-pi-player-ui
ok "service installed and enabled"

# --- 4. reboot ---------------------------------------------------------------

step "Done. Rebooting in 5 seconds to hand the display to the Qt UI (Ctrl-C to abort)"
sleep 5
sudo reboot
