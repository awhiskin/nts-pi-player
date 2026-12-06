#!/usr/bin/env bash
# Bootstrap the NTS Pi Player on a fresh Raspberry Pi.
# Run from the repo root or from anywhere — the script locates itself.
# Idempotent: safe to re-run after fixing a problem.

set -euo pipefail

# --- helpers -----------------------------------------------------------------

c_red()   { printf '\033[1;31m%s\033[0m\n' "$*"; }
c_green() { printf '\033[1;32m%s\033[0m\n' "$*"; }
c_blue()  { printf '\033[1;34m%s\033[0m\n' "$*"; }

step() { c_blue "==> $*"; }
ok()   { c_green "    ✓ $*"; }
die()  { c_red "ERROR: $*" >&2; exit 1; }

# --- locate the repo ---------------------------------------------------------

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_DIR}"

# --- preflight ---------------------------------------------------------------

[ "$(id -u)" -eq 0 ] && die "Run this as your normal user, not root. The script calls sudo where needed."

if [ ! -f /proc/device-tree/model ] || ! grep -qi "raspberry pi" /proc/device-tree/model; then
  die "This doesn't look like a Raspberry Pi. Refusing to continue."
fi

[ -f "${REPO_DIR}/backend/app.py" ] || die "Can't find backend/app.py. Run from a clone of nts-pi-player."

step "Caching sudo credentials (you may be prompted once)"
sudo -v

# --- 1. apt packages ---------------------------------------------------------

step "Installing system packages via apt"
sudo apt update
sudo apt install -y \
  mpv yt-dlp \
  python3-venv python3-gpiozero python3-lgpio python3-websockets \
  alsa-utils \
  xserver-xorg xinit openbox chromium x11-xserver-utils \
  git
ok "apt packages installed"

# --- 2. python venv + pip ----------------------------------------------------

step "Setting up the Python virtualenv"
if [ ! -d "${REPO_DIR}/.venv" ]; then
  python3 -m venv --system-site-packages "${REPO_DIR}/.venv"
  ok "venv created at ${REPO_DIR}/.venv"
else
  ok "venv already exists, skipping create"
fi

"${REPO_DIR}/.venv/bin/pip" install --quiet -r "${REPO_DIR}/requirements.txt"
ok "Python deps installed"

# --- 3. systemd unit ---------------------------------------------------------

step "Installing nts-pi-player.service"
USER_NAME="$(whoami)"

sudo tee /etc/systemd/system/nts-pi-player.service >/dev/null <<EOF
[Unit]
Description=NTS Pi Player backend
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${USER_NAME}
WorkingDirectory=${REPO_DIR}
Environment=PATH=${REPO_DIR}/.venv/bin:/usr/local/bin:/usr/bin:/bin
# Recent Listens layout: none (default, one flat list) or genre.
# Environment=NTS_RECENT_GROUPING=genre
ExecStart=${REPO_DIR}/.venv/bin/uvicorn backend.app:app --host 0.0.0.0 --port 8000
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now nts-pi-player
ok "service installed, enabled, and started"

# --- 4. boot-to-console autologin -------------------------------------------

step "Configuring boot to console with autologin"
sudo raspi-config nonint do_boot_behaviour B2
ok "boot behaviour set (takes effect on next reboot)"

# --- 5. ~/.bash_profile startx hook -----------------------------------------

step "Adding startx hook to ~/.bash_profile"
PROFILE="${HOME}/.bash_profile"
MARKER="# nts-pi-player startx hook"

if grep -qF "${MARKER}" "${PROFILE}" 2>/dev/null; then
  ok "startx hook already present, skipping"
else
  cat >> "${PROFILE}" <<'EOF'

# nts-pi-player startx hook
if [ -z "$DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then
  exec startx -- -nocursor -br
fi
EOF
  ok "startx hook appended"
fi

# --- 6. openbox autostart (kiosk launcher) -----------------------------------

step "Installing openbox kiosk autostart"
AUTOSTART="${HOME}/.config/openbox/autostart"
mkdir -p "$(dirname "${AUTOSTART}")"

if [ -f "${AUTOSTART}" ] && ! grep -qF "nts-pi-player kiosk" "${AUTOSTART}"; then
  c_red "    ! ${AUTOSTART} already exists and isn't ours. Leaving it alone."
  c_red "      Inspect it manually and either remove or merge before re-running."
else
  cat > "${AUTOSTART}" <<'EOF'
# nts-pi-player kiosk autostart

# Blank the backlight before Chromium starts — the dimmer fades it back
# up once the frontend signals ready, hiding the Chromium white flash
# that's visible at full brightness on a kiosk restart.
echo 0 > /sys/class/backlight/10-0045/brightness

# Rotate DSI panel to landscape (KMS reports panel as native portrait)
xrandr --output DSI-1 --rotate left

# Paint the X root window black so the pre-Chromium flash is not white
xsetroot -solid black

# Disable screen blanking and DPMS power-off
xset s off
xset -dpms
xset s noblank

# Wait for the backend to come up
while ! curl -sf http://127.0.0.1:8000/ >/dev/null; do
  sleep 0.5
done

# Launch Chromium kiosk pointed at the local backend
chromium \
  --kiosk \
  --noerrdialogs \
  --disable-infobars \
  --no-first-run \
  --disable-features=TranslateUI \
  --check-for-update-interval=31536000 \
  --disable-pinch \
  --overscroll-history-navigation=0 \
  --force-device-scale-factor=1.50 \
  --default-background-color=FF000000 \
  --ignore-gpu-blocklist \
  --enable-gpu-rasterization \
  --enable-zero-copy \
  http://127.0.0.1:8000/
EOF
  ok "openbox autostart written"
fi

# --- 7. udev rule to blank the backlight at boot -----------------------------

step "Installing udev rule to blank backlight on device-add"
sudo tee /etc/udev/rules.d/99-nts-pi-player-backlight.rules >/dev/null <<'EOF'
# nts-pi-player: blank the Touch Display 2 backlight the moment the panel
# driver registers. Hides the white Chromium-loading flash visible at full
# brightness during boot. The backend fades the screen back up once the
# kiosk renders.
#
# ACTION=="add" is REQUIRED — without it, every brightness write would
# trigger a "change" event that re-applies this rule and instantly snaps
# the brightness back to 0, fighting the backend forever.
SUBSYSTEM=="backlight", KERNEL=="10-0045", ACTION=="add", ATTR{brightness}="0"
EOF
sudo udevadm control --reload
ok "udev rule installed"

# --- 8. restart-kiosk alias + passwordless sudoers --------------------------

step "Installing restart-kiosk alias and passwordless sudo entry"
if grep -qF "alias restart-kiosk=" ~/.bashrc 2>/dev/null; then
  ok "alias already present in ~/.bashrc"
else
  cat >> ~/.bashrc <<'EOF'

# Restart the kiosk session (bounces getty -> X -> openbox -> chromium)
alias restart-kiosk="sudo systemctl restart getty@tty1"
EOF
  ok "alias appended to ~/.bashrc"
fi

# Validate before installing — a malformed sudoers file locks you out.
TMP_SUDO=$(mktemp)
echo "${USER_NAME} ALL=(ALL) NOPASSWD: /bin/systemctl restart getty@tty1" > "${TMP_SUDO}"
if sudo visudo -cf "${TMP_SUDO}" >/dev/null; then
  sudo install -m 440 -o root -g root "${TMP_SUDO}" /etc/sudoers.d/restart-kiosk
  ok "sudoers drop-in installed at /etc/sudoers.d/restart-kiosk"
else
  c_red "    ! sudoers file failed validation, NOT installing"
fi
rm -f "${TMP_SUDO}"

# --- 9. DAC HAT maximum level ------------------------------------------------
# The backend plays through an add-on DAC (HAT / USB) when one is present,
# else the onboard jack (see backend/player.py). A DAC's hardware level is
# the ceiling the app's volume works under: app 100% = this level. Many
# DACs come up at full output (0 dB), which is very loud, so offer a lower
# ceiling before the smoke test plays anything.

step "Checking for a DAC HAT"
DAC_CARD="$(sed -nE 's/^ *[0-9]+ \[([^ ]+) *\]:.*/\1/p' /proc/asound/cards 2>/dev/null \
  | grep -viE '^(Headphones|vc4hdmi[0-9]*|HDMI[0-9]*|b1|b2)$' | head -n1 || true)"

if [ -z "${DAC_CARD}" ]; then
  ok "no add-on DAC found, audio will use the onboard 3.5mm jack"
elif ! amixer -c "${DAC_CARD}" sget Digital >/dev/null 2>&1; then
  ok "DAC '${DAC_CARD}' found, but it has no 'Digital' level control. Leaving its level alone."
else
  CUR_DB="$(amixer -c "${DAC_CARD}" sget Digital | grep -oE '\[-?[0-9.]+dB\]' | head -n1 | tr -d '[]')"
  ok "DAC '${DAC_CARD}' found, maximum level currently ${CUR_DB:-unknown}"
  echo "    The app's 100% volume plays at this level. 0 dB is the DAC's full output;"
  echo "    lower it (e.g. -10) if that's too loud for your speaker or amp."
  while true; do
    read -r -p "    Maximum level in dB, or Enter to leave it at full output (0 dB): " DAC_DB
    DAC_DB="${DAC_DB:-0}"
    DAC_DB="${DAC_DB%[dD][bB]}"
    DAC_DB="${DAC_DB// /}"
    if [[ "${DAC_DB}" =~ ^-?[0-9]+(\.[0-9]+)?$ ]] \
       && awk -v v="${DAC_DB}" 'BEGIN { exit !(v <= 0 && v >= -100) }'; then
      break
    fi
    c_red "    ! Enter a number from -100 to 0 (e.g. -10)."
  done
  amixer -c "${DAC_CARD}" -q sset Digital -- "${DAC_DB}dB"
  # Persist across reboots (/var/lib/alsa/asound.state, restored at boot).
  sudo alsactl store
  ok "maximum level set to ${DAC_DB} dB and saved"
fi

# --- 10. smoke test: play Channel 1, prompt for confirmation -----------------

step "Smoke test: playing NTS Channel 1 for ~6 seconds"

# Give the freshly-started service a moment to be ready to accept WS clients
for _ in $(seq 1 20); do
  if curl -sf http://127.0.0.1:8000/ >/dev/null; then break; fi
  sleep 0.5
done

python3 - <<'PY'
import asyncio, json
from websockets.asyncio.client import connect

async def main():
    async with connect("ws://127.0.0.1:8000/ws") as ws:
        await ws.send(json.dumps({"type": "play", "card_id": "channel-1"}))

asyncio.run(main())
PY

sleep 6

echo
read -r -p "    Did you hear NTS Channel 1? [y/N] " ANSWER
echo

case "${ANSWER:-N}" in
  [Yy]*)
    ok "Audio confirmed."
    ;;
  *)
    c_red "Audio not confirmed. Setup is technically complete but the smoke test failed."
    c_red "Diagnostics:"
    c_red "  - Check audio output: sudo raspi-config -> System Options -> Audio"
    c_red "  - Service status:    systemctl status nts-pi-player"
    c_red "  - Service logs:      journalctl -u nts-pi-player -n 50"
    c_red "After fixing, restart the service (sudo systemctl restart nts-pi-player)"
    c_red "or re-run this script."
    exit 1
    ;;
esac

# --- 11. final reboot --------------------------------------------------------

step "All steps complete. Rebooting in 5 seconds (Ctrl-C to abort)"
sleep 5
sudo reboot
