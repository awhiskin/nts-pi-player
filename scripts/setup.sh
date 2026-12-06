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
    # Enter keeps the level the DAC is at now, so a re-run never turns it up.
    KEEP_DB="${CUR_DB%dB}"
    [[ "${KEEP_DB}" =~ ^-?[0-9]+(\.[0-9]+)?$ ]] || KEEP_DB=0
    read -r -p "    Maximum level in dB, or Enter to keep ${KEEP_DB} dB: " DAC_DB
    DAC_DB="${DAC_DB:-${KEEP_DB}}"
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

# --- audio output for the receivers (AirPlay, Spotify) -----------------------
# Same card rule as backend/player.py: the add-on DAC (found in step 9),
# else the onboard jack, else ALSA's default.

if [ -n "${DAC_CARD:-}" ]; then
  OUTPUT_CARD="${DAC_CARD}"
elif grep -qE '^ *[0-9]+ \[Headphones *\]' /proc/asound/cards 2>/dev/null; then
  OUTPUT_CARD="Headphones"
else
  OUTPUT_CARD=""
fi
if [ -n "${OUTPUT_CARD}" ]; then
  OUTPUT_DEVICE="plughw:CARD=${OUTPUT_CARD},DEV=0"
else
  OUTPUT_DEVICE="default"
fi

# --- 10. AirPlay receiver (shairport-sync) -----------------------------------
# The Pi doubles as an AirPlay 2 speaker. shairport-sync plays straight to
# the same DAC; its session hooks tell the backend to stop NTS first and
# when AirPlay is over. Trixie's shairport-sync package is built without
# AirPlay 2 and nqptp isn't packaged, so both are built from source at
# pinned tags (a few minutes on a Pi; skipped when already installed).
# Skip the whole step with NTS_AIRPLAY=0. NTS_SPEAKER_NAME is the name both
# receivers show (default "Pi Speakers"; "%H" = the hostname);
# NTS_AIRPLAY_NAME overrides it for AirPlay. NTS_AIRPLAY_VOLUME is the
# starting volume, -30 to 0 (default -10).
# See docs/superpowers/specs/2026-12-06-airplay-receiver-design.md.

SHAIRPORT_TAG="5.6.3"
NQPTP_TAG="1.2.9"
AIRPLAY_PIPE_DIR="/run/nts-pi-player"
AIRPLAY_PIPE="${AIRPLAY_PIPE_DIR}/airplay-metadata"

SPEAKER_NAME="${NTS_SPEAKER_NAME:-Pi Speakers}"
AIRPLAY_NAME="${NTS_AIRPLAY_NAME:-${SPEAKER_NAME}}"
AIRPLAY_VOLUME="${NTS_AIRPLAY_VOLUME:--10}"

# Checked up front: both receivers use it.
case "${SPEAKER_NAME}" in
  ""|*'"'*|*\\*) die "NTS_SPEAKER_NAME must be non-empty and can't contain \" or \\." ;;
esac
SPOTIFY_VOLUME="${NTS_SPOTIFY_VOLUME:-25}"
if ! [[ "${SPOTIFY_VOLUME}" =~ ^[0-9]+$ ]] || [ "${SPOTIFY_VOLUME}" -gt 100 ]; then
  die "NTS_SPOTIFY_VOLUME must be a whole number from 0 to 100 (got '${SPOTIFY_VOLUME}')."
fi
SPOTIFY_VOLUME="$((10#${SPOTIFY_VOLUME}))"

if [ "${NTS_AIRPLAY:-1}" = "0" ]; then
  step "Skipping AirPlay receiver (NTS_AIRPLAY=0)"
else
  # Check the settings before spending minutes on a build.
  case "${AIRPLAY_NAME}" in
    ""|*'"'*|*\\*) die "NTS_AIRPLAY_NAME must be non-empty and can't contain \" or \\." ;;
  esac
  if ! [[ "${AIRPLAY_VOLUME}" =~ ^-?[0-9]+(\.[0-9]+)?$ ]] \
     || ! awk -v v="${AIRPLAY_VOLUME}" 'BEGIN { exit !(v >= -30 && v <= 0) }'; then
    die "NTS_AIRPLAY_VOLUME must be a number from -30 to 0 (got '${AIRPLAY_VOLUME}')."
  fi
  # shairport-sync wants a decimal point in it.
  [[ "${AIRPLAY_VOLUME}" == *.* ]] || AIRPLAY_VOLUME="${AIRPLAY_VOLUME}.0"

  step "Installing AirPlay receiver (shairport-sync ${SHAIRPORT_TAG}, nqptp ${NQPTP_TAG})"
  SRC_DIR="${HOME}/.cache/nts-pi-player/src"
  mkdir -p "${SRC_DIR}"

  # Build deps from shairport-sync's BUILD.md, plus glib for gdbus-codegen
  # (D-Bus interface) and curl for the session hooks.
  sudo apt install -y --no-install-recommends \
    build-essential git autoconf automake libtool \
    libpopt-dev libconfig-dev libasound2-dev avahi-daemon libavahi-client-dev \
    libssl-dev libsoxr-dev libplist-dev libsodium-dev uuid-dev libgcrypt-dev \
    xxd libplist-utils libavutil-dev libavcodec-dev libavformat-dev \
    systemd-dev libglib2.0-dev curl
  ok "build dependencies installed"

  # fetch_tag <repo-url> <dir> <tag>: shallow clone (or re-fetch) at a tag.
  fetch_tag() {
    local url="$1" dir="$2" tag="$3"
    if [ -d "${dir}/.git" ]; then
      git -C "${dir}" fetch --depth 1 origin "refs/tags/${tag}:refs/tags/${tag}"
      git -C "${dir}" checkout -q --force "${tag}"
      git -C "${dir}" clean -qfdx
    else
      rm -rf "${dir}"
      git clone -q --depth 1 --branch "${tag}" "${url}" "${dir}"
    fi
  }

  # Captured, not piped into grep -q: with pipefail, grep exiting early
  # would fail the pipeline and force a rebuild.
  NQPTP_VERSION="$(nqptp -V 2>&1 || true)"
  SHAIRPORT_VERSION="$(shairport-sync -V 2>&1 || true)"

  if [[ "${NQPTP_VERSION}" == *"${NQPTP_TAG}"* ]]; then
    ok "nqptp ${NQPTP_TAG} already installed"
    NQPTP_CHANGED=0
  else
    fetch_tag https://github.com/mikebrady/nqptp.git "${SRC_DIR}/nqptp" "${NQPTP_TAG}"
    (
      cd "${SRC_DIR}/nqptp"
      autoreconf -fi
      ./configure --with-systemd-startup
      make -j"$(nproc)"
      sudo make install
    )
    ok "nqptp ${NQPTP_TAG} built and installed"
    NQPTP_CHANGED=1
  fi

  if [[ "${SHAIRPORT_VERSION}" == *"${SHAIRPORT_TAG}"* && "${SHAIRPORT_VERSION}" == *AirPlay2* ]]; then
    ok "shairport-sync ${SHAIRPORT_TAG} (AirPlay 2) already installed"
  else
    fetch_tag https://github.com/mikebrady/shairport-sync.git "${SRC_DIR}/shairport-sync" "${SHAIRPORT_TAG}"
    (
      cd "${SRC_DIR}/shairport-sync"
      autoreconf -fi
      ./configure --sysconfdir=/etc --with-alsa --with-soxr --with-avahi \
        --with-ssl=openssl --with-systemd-startup --with-airplay-2 \
        --with-dbus-interface --with-metadata
      make -j"$(nproc)"
      # Also creates the shairport-sync user (in the audio group), its
      # systemd unit and D-Bus policy. Leaves /etc/shairport-sync.conf
      # alone if it exists, which is why it's (re)written below.
      sudo make install
    )
    ok "shairport-sync ${SHAIRPORT_TAG} built and installed"
  fi

  # Metadata FIFO in /run (not /tmp: a PrivateTmp= on either service would
  # hide it). shairport-sync writes, the backend reads. Recreated at boot.
  sudo tee /etc/tmpfiles.d/nts-pi-player-airplay.conf >/dev/null <<EOF
# nts-pi-player: shairport-sync metadata pipe (see scripts/setup.sh)
d ${AIRPLAY_PIPE_DIR} 0755 ${USER_NAME} ${USER_NAME} -
p ${AIRPLAY_PIPE} 0666 ${USER_NAME} ${USER_NAME} -
EOF
  sudo systemd-tmpfiles --create /etc/tmpfiles.d/nts-pi-player-airplay.conf
  ok "metadata pipe at ${AIRPLAY_PIPE}"

  if [ "${OUTPUT_DEVICE}" = "default" ]; then
    c_red "    ! No DAC or onboard jack found; AirPlay will use ALSA's default device."
  fi
  AIRPLAY_DEVICE="${OUTPUT_DEVICE}"

  # Escape the name for the sed replacement (\, & and the | delimiter).
  AIRPLAY_NAME_SED="$(printf '%s' "${AIRPLAY_NAME}" | sed -e 's/[\\&|]/\\&/g')"
  sed -e "s|@OUTPUT_DEVICE@|${AIRPLAY_DEVICE}|g" \
      -e "s|@AIRPLAY_NAME@|${AIRPLAY_NAME_SED}|g" \
      -e "s|@AIRPLAY_VOLUME@|${AIRPLAY_VOLUME}|g" \
      -e "s|@BACKEND@|http://127.0.0.1:8000|g" \
      -e "s|@METADATA_PIPE@|${AIRPLAY_PIPE}|g" \
      "${REPO_DIR}/scripts/shairport-sync.conf.in" \
    | sudo tee /etc/shairport-sync.conf >/dev/null
  ok "/etc/shairport-sync.conf written (output ${AIRPLAY_DEVICE}, starting volume ${AIRPLAY_VOLUME})"

  sudo systemctl daemon-reload
  # make install drops its D-Bus policy in before it creates the
  # shairport-sync user, so the bus may have loaded it with an "unknown
  # user" and refuse shairport-sync its name (no DropSession). Reload.
  sudo systemctl reload dbus
  sudo systemctl enable nqptp shairport-sync >/dev/null
  # nqptp first: shairport-sync must (re)start after it.
  if [ "${NQPTP_CHANGED}" = "1" ] || ! systemctl is-active --quiet nqptp; then
    sudo systemctl restart nqptp
  fi
  sudo systemctl restart shairport-sync
  # The backend reads the pipe; restart it so it picks up a new one.
  sudo systemctl restart nts-pi-player
  if [ "${AIRPLAY_NAME}" = "%H" ]; then
    ok "AirPlay receiver running as \"$(hostname | sed 's/./\U&/')\""
  else
    ok "AirPlay receiver running as \"${AIRPLAY_NAME}\""
  fi
fi

# --- 11. Spotify Connect receiver (go-librespot) -----------------------------
# The Pi also shows up in Spotify's device list (Premium needed). go-librespot
# plays straight to the same DAC and reports its state to the backend over a
# local WebSocket, which stops NTS first and hands back afterwards. Installed
# from the pinned release binary (arm64 only). Skip with NTS_SPOTIFY=0; the
# name is NTS_SPEAKER_NAME ("%H" = the hostname). NTS_SPOTIFY_VOLUME is the
# volume it starts at after a restart or reboot, 0-100 (default 25).
# See docs/superpowers/specs/2026-12-06-spotify-receiver-design.md.

GO_LIBRESPOT_VERSION="v0.10.7"
GO_LIBRESPOT_SHA256="1959a87033c5d8ff012e6f8acd1ca1994234104455d9796b688c8d2193e7f28b"
GO_LIBRESPOT_URL="https://github.com/devgianlu/go-librespot/releases/download/${GO_LIBRESPOT_VERSION}/go-librespot_linux_arm64.tar.gz"
GO_LIBRESPOT_BIN="/usr/local/bin/go-librespot"
GO_LIBRESPOT_MARKER="/usr/local/share/nts-pi-player/go-librespot.version"
GO_LIBRESPOT_DIR="/var/lib/nts-pi-player/go-librespot"

if [ "${NTS_SPOTIFY:-1}" = "0" ]; then
  step "Skipping Spotify receiver (NTS_SPOTIFY=0)"
elif [ "$(uname -m)" != "aarch64" ]; then
  c_red "    ! Skipping Spotify receiver: go-librespot is installed for 64-bit ARM only (this is $(uname -m))."
else
  step "Installing Spotify receiver (go-librespot ${GO_LIBRESPOT_VERSION})"
  sudo apt install -y libasound2t64 avahi-daemon
  ok "dependencies installed"

  if [ -x "${GO_LIBRESPOT_BIN}" ] && [ "$(cat "${GO_LIBRESPOT_MARKER}" 2>/dev/null || true)" = "${GO_LIBRESPOT_VERSION}" ]; then
    ok "go-librespot ${GO_LIBRESPOT_VERSION} already installed"
  else
    GL_TMP="$(mktemp -d)"
    curl -fsSL -o "${GL_TMP}/go-librespot.tar.gz" "${GO_LIBRESPOT_URL}"
    GL_SUM="$(sha256sum "${GL_TMP}/go-librespot.tar.gz" | cut -d' ' -f1)"
    if [ "${GL_SUM}" != "${GO_LIBRESPOT_SHA256}" ]; then
      rm -rf "${GL_TMP}"
      die "go-librespot download doesn't match the pinned SHA-256 (got ${GL_SUM})."
    fi
    tar -xzf "${GL_TMP}/go-librespot.tar.gz" -C "${GL_TMP}" go-librespot
    sudo install -m 755 "${GL_TMP}/go-librespot" "${GO_LIBRESPOT_BIN}"
    rm -rf "${GL_TMP}"
    sudo install -d "$(dirname "${GO_LIBRESPOT_MARKER}")"
    echo "${GO_LIBRESPOT_VERSION}" | sudo tee "${GO_LIBRESPOT_MARKER}" >/dev/null
    ok "go-librespot ${GO_LIBRESPOT_VERSION} installed"
  fi

  # %H isn't expanded by go-librespot; do it here.
  SPOTIFY_NAME="${SPEAKER_NAME//%H/$(hostname | sed 's/./\U&/')}"
  if [ "${OUTPUT_DEVICE}" = "default" ]; then
    c_red "    ! No DAC or onboard jack found; Spotify will use ALSA's default device."
  fi

  # State (the zeroconf device ID, remembered volume) lives here.
  sudo install -d -o "${USER_NAME}" -g "${USER_NAME}" "${GO_LIBRESPOT_DIR}"
  # Escape for the sed replacement (\, & and the | delimiter).
  SPOTIFY_NAME_SED="$(printf '%s' "${SPOTIFY_NAME}" | sed -e 's/[\\&|]/\\&/g')"
  sed -e "s|@DEVICE_NAME@|${SPOTIFY_NAME_SED}|g" \
      -e "s|@AUDIO_DEVICE@|${OUTPUT_DEVICE}|g" \
      -e "s|@SPOTIFY_VOLUME@|${SPOTIFY_VOLUME}|g" \
      "${REPO_DIR}/scripts/go-librespot.yml.in" \
    | sudo -u "${USER_NAME}" tee "${GO_LIBRESPOT_DIR}/config.yml" >/dev/null
  ok "${GO_LIBRESPOT_DIR}/config.yml written (output ${OUTPUT_DEVICE}, starting volume ${SPOTIFY_VOLUME}%)"

  sudo tee /etc/systemd/system/go-librespot.service >/dev/null <<EOF
[Unit]
Description=go-librespot Spotify Connect receiver
After=network-online.target sound.target avahi-daemon.service
Wants=network-online.target avahi-daemon.service

[Service]
Type=simple
User=${USER_NAME}
SupplementaryGroups=audio
ExecStart=${GO_LIBRESPOT_BIN} --config_dir ${GO_LIBRESPOT_DIR}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

  sudo systemctl daemon-reload
  sudo systemctl enable go-librespot >/dev/null
  sudo systemctl restart go-librespot
  # The backend connects to go-librespot's event socket; restart it so it
  # picks up a fresh one.
  sudo systemctl restart nts-pi-player
  ok "Spotify receiver running as \"${SPOTIFY_NAME}\""
fi

# --- 12. smoke test: play Channel 1, prompt for confirmation -----------------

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

# --- 13. final reboot --------------------------------------------------------

step "All steps complete. Rebooting in 5 seconds (Ctrl-C to abort)"
sleep 5
sudo reboot
