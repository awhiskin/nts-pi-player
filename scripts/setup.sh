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

# Receiver settings, checked before anything is installed. Both receivers
# use the name; the backend's unit (step 3) carries the Spotify volume.
SPEAKER_NAME="${NTS_SPEAKER_NAME:-Pi Speakers}"
case "${SPEAKER_NAME}" in
  ""|*'"'*|*\\*) die "NTS_SPEAKER_NAME must be non-empty and can't contain \" or \\." ;;
esac
SPOTIFY_VOLUME="${NTS_SPOTIFY_VOLUME:-25}"
if ! [[ "${SPOTIFY_VOLUME}" =~ ^[0-9]+$ ]] || [ "${SPOTIFY_VOLUME}" -gt 100 ]; then
  die "NTS_SPOTIFY_VOLUME must be a whole number from 0 to 100 (got '${SPOTIFY_VOLUME}')."
fi
SPOTIFY_VOLUME="$((10#${SPOTIFY_VOLUME}))"

step "Caching sudo credentials (you may be prompted once)"
sudo -n true 2>/dev/null || sudo -v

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
# Spotify volume set at the start of each session (NTS_SPOTIFY_VOLUME).
Environment=NTS_SPOTIFY_VOLUME=${SPOTIFY_VOLUME}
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

AIRPLAY_NAME="${NTS_AIRPLAY_NAME:-${SPEAKER_NAME}}"
AIRPLAY_VOLUME="${NTS_AIRPLAY_VOLUME:--10}"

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

# --- 11. Spotify Connect receiver (Spotify Soloist) --------------------------
# The Pi also shows up in Spotify's device list, for Free and Premium
# accounts. Soloist is Spotify's official receiver; it only plays through
# PipeWire, so a private PipeWire + WirePlumber pair (system services, not
# the desktop's per-user ones) drives the same DAC and opens it only while
# Spotify plays. The backend follows Soloist over a local WebSocket: it
# stops NTS first and hands back afterwards. Soloist needs an API key once
# (NTS_SOLOIST_API_KEY, else a hidden prompt). Builds expire 90 days after
# they're made, so nts-soloist-update fetches the latest one weekly.
# arm64 only. Skip with NTS_SPOTIFY=0; the name is NTS_SPEAKER_NAME ("%H" =
# the hostname). NTS_SPOTIFY_VOLUME is the volume each session starts at,
# 0-100 (default 25).
# See docs/superpowers/specs/2026-12-06-spotify-soloist-design.md.

# The receiver this replaces. Removed even with NTS_SPOTIFY=0.
if [ -f /etc/systemd/system/go-librespot.service ]; then
  step "Removing the old Spotify receiver (go-librespot)"
  sudo systemctl disable --now go-librespot >/dev/null 2>&1 || true
  sudo rm -f /etc/systemd/system/go-librespot.service \
    /usr/local/bin/go-librespot /usr/local/share/nts-pi-player/go-librespot.version
  sudo rm -rf /var/lib/nts-pi-player/go-librespot
  sudo systemctl daemon-reload
  ok "go-librespot removed"
fi

SOLOIST_BIN="/usr/local/bin/soloist"
SOLOIST_UPDATE="/usr/local/bin/nts-soloist-update"
SOLOIST_DIR="/var/lib/nts-pi-player/soloist"
SOLOIST_DATA="${SOLOIST_DIR}/data"
SOLOIST_CONFIG="${SOLOIST_DIR}/config"
SOLOIST_STATE="${SOLOIST_DIR}/state"
SOLOIST_CACHE="/var/cache/nts-pi-player/soloist"
SOLOIST_RUN="/run/nts-soloist"
SOLOIST_KEY_MARKER="${SOLOIST_DATA}/.nts-key-set"

if [ "${NTS_SPOTIFY:-1}" = "0" ]; then
  step "Skipping Spotify receiver (NTS_SPOTIFY=0)"
elif [ "$(uname -m)" != "aarch64" ]; then
  c_red "    ! Skipping Spotify receiver: Soloist is installed for 64-bit ARM only (this is $(uname -m))."
else
  step "Installing Spotify receiver (Spotify Soloist)"
  sudo apt install -y --no-install-recommends pipewire pipewire-bin wireplumber curl
  ok "dependencies installed"

  # The packages enable per-user PipeWire for every login, including the
  # kiosk's autologin. Nothing here uses it, and its WirePlumber would
  # manage the sound cards, so keep it off.
  sudo systemctl --global mask pipewire.socket pipewire.service wireplumber.service >/dev/null
  ok "per-user PipeWire masked"

  sudo install -m 755 "${REPO_DIR}/scripts/nts-soloist-update" "${SOLOIST_UPDATE}"
  if sudo "${SOLOIST_UPDATE}"; then
    ok "Soloist installed at ${SOLOIST_BIN}"
  elif [ -x "${SOLOIST_BIN}" ]; then
    c_red "    ! Couldn't check for a newer Soloist; keeping the installed one."
  else
    die "Couldn't download Soloist from Spotify."
  fi

  # The data dir holds the API key and login: owner only.
  sudo install -d -m 700 -o "${USER_NAME}" -g "${USER_NAME}" "${SOLOIST_DATA}"
  for d in "${SOLOIST_STATE}" \
           "${SOLOIST_CONFIG}/pipewire/pipewire.conf.d" \
           "${SOLOIST_CONFIG}/wireplumber/wireplumber.conf.d" \
           "${SOLOIST_CACHE}"; do
    sudo install -d -o "${USER_NAME}" -g "${USER_NAME}" "${d}"
  done

  # API key: stored once by soloist itself in its data dir. Only ever passed
  # on stdin, never echoed, logged or put on a command line. A key in
  # NTS_SOLOIST_API_KEY replaces the stored one.
  SOLOIST_KEY="${NTS_SOLOIST_API_KEY:-}"
  unset NTS_SOLOIST_API_KEY
  if [ -z "${SOLOIST_KEY}" ] && [ -f "${SOLOIST_KEY_MARKER}" ]; then
    ok "Soloist API key already stored"
  else
    if [ -z "${SOLOIST_KEY}" ]; then
      echo "    Soloist needs an API key once. Create one (with a Premium account) at"
      echo "    https://developer.spotify.com/dashboard/soloist"
      while [ -z "${SOLOIST_KEY}" ]; do
        read -rs -p "    Paste the API key (hidden; Ctrl-C to stop): " SOLOIST_KEY \
          || die "No API key given (set NTS_SOLOIST_API_KEY, or skip Spotify with NTS_SPOTIFY=0)."
        echo
      done
    fi
    if printf '%s\n' "${SOLOIST_KEY}" \
        | sudo -u "${USER_NAME}" "${SOLOIST_BIN}" setup-api-key --data-dir "${SOLOIST_DATA}" >/dev/null; then
      unset SOLOIST_KEY
      sudo -u "${USER_NAME}" touch "${SOLOIST_KEY_MARKER}"
      ok "Soloist API key stored"
    else
      unset SOLOIST_KEY
      die "soloist setup-api-key failed. Check the key and re-run (or skip Spotify with NTS_SPOTIFY=0)."
    fi
  fi

  if [ "${OUTPUT_DEVICE}" = "default" ]; then
    c_red "    ! No DAC or onboard jack found; Spotify will use ALSA's default device."
  fi
  sed -e "s|@AUDIO_DEVICE@|${OUTPUT_DEVICE}|g" \
      "${REPO_DIR}/scripts/soloist-pipewire.conf.in" \
    | sudo -u "${USER_NAME}" tee "${SOLOIST_CONFIG}/pipewire/pipewire.conf.d/nts.conf" >/dev/null
  sudo -u "${USER_NAME}" cp "${REPO_DIR}/scripts/soloist-wireplumber.conf" \
    "${SOLOIST_CONFIG}/wireplumber/wireplumber.conf.d/nts.conf"
  ok "PipeWire config written (output ${OUTPUT_DEVICE})"

  # %H isn't expanded by Soloist; do it here. In the unit, % and $ would be
  # systemd specifiers / variables, so double them.
  SPOTIFY_NAME="${SPEAKER_NAME//%H/$(hostname | sed 's/./\U&/')}"
  SPOTIFY_NAME_UNIT="${SPOTIFY_NAME//%/%%}"
  SPOTIFY_NAME_UNIT="${SPOTIFY_NAME_UNIT//\$/\$\$}"

  # All three share one runtime dir (PipeWire's socket) and config root.
  SOLOIST_ENV="Environment=XDG_RUNTIME_DIR=${SOLOIST_RUN} XDG_CONFIG_HOME=${SOLOIST_CONFIG} XDG_STATE_HOME=${SOLOIST_STATE}"

  sudo tee /etc/systemd/system/nts-pipewire.service >/dev/null <<EOF
[Unit]
Description=PipeWire for the Spotify receiver (nts-pi-player)
After=sound.target

[Service]
Type=simple
User=${USER_NAME}
SupplementaryGroups=audio
RuntimeDirectory=nts-soloist
RuntimeDirectoryPreserve=yes
${SOLOIST_ENV}
ExecStart=/usr/bin/pipewire
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

  sudo tee /etc/systemd/system/nts-wireplumber.service >/dev/null <<EOF
[Unit]
Description=WirePlumber for the Spotify receiver (nts-pi-player)
After=nts-pipewire.service
Requires=nts-pipewire.service

[Service]
Type=simple
User=${USER_NAME}
SupplementaryGroups=audio
${SOLOIST_ENV}
ExecStart=/usr/bin/wireplumber
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

  sudo tee /etc/systemd/system/nts-soloist.service >/dev/null <<EOF
[Unit]
Description=Spotify Soloist Connect receiver (nts-pi-player)
After=nts-wireplumber.service network-online.target
Requires=nts-wireplumber.service
Wants=network-online.target

[Service]
Type=simple
User=${USER_NAME}
SupplementaryGroups=audio
${SOLOIST_ENV}
ExecStart=${SOLOIST_BIN} -n "${SPOTIFY_NAME_UNIT}" -D ${SOLOIST_DATA} -C ${SOLOIST_CACHE} -z 200 -i ${SPOTIFY_VOLUME} -d nts_dac -w 127.0.0.1:3678
Restart=on-failure
RestartSec=5
# An expired build exits 10; restarting won't help (the update timer will).
RestartPreventExitStatus=10

[Install]
WantedBy=multi-user.target
EOF

  sudo tee /etc/systemd/system/nts-soloist-update.service >/dev/null <<EOF
[Unit]
Description=Update Spotify Soloist (nts-pi-player)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=${SOLOIST_UPDATE}
EOF

  sudo tee /etc/systemd/system/nts-soloist-update.timer >/dev/null <<EOF
[Unit]
Description=Weekly Spotify Soloist update (nts-pi-player)

[Timer]
OnCalendar=weekly
RandomizedDelaySec=6h
Persistent=true

[Install]
WantedBy=timers.target
EOF

  sudo systemctl daemon-reload
  sudo systemctl enable nts-pipewire nts-wireplumber nts-soloist >/dev/null
  sudo systemctl enable --now nts-soloist-update.timer >/dev/null
  # systemd starts them in order: PipeWire, WirePlumber, Soloist.
  sudo systemctl restart nts-pipewire nts-wireplumber nts-soloist
  # The backend connects to Soloist's WebSocket and reads the volume from
  # its unit; restart it so it picks up both.
  sudo systemctl restart nts-pi-player
  ok "Spotify receiver running as \"${SPOTIFY_NAME}\" (starting volume ${SPOTIFY_VOLUME}%, updates weekly)"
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
