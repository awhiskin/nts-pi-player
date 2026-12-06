# NTS Pi Player

A self-contained NTS Radio player for Raspberry Pi 4/5 with a small HDMI screen and a single rotary encoder. Full design lives in [`nts-pi-player-spec.md`](nts-pi-player-spec.md).

This README covers two things: deploying onto a Pi, and running the dev server on macOS.

---

## Hardware

- Raspberry Pi 4 or 5 (any RAM tier)
- HDMI display
- One rotary encoder with integrated push-switch (e.g. KY-040 or similar)

### Encoder wiring

| Encoder pin | GPIO  | Pin #         |
|-------------|-------|---------------|
| 5V/3v3      | —     | 1             |
| S1          | 17    | 11            |
| S2          | 27    | 13            |
| KEY         | 22    | 15            |
| GND         | —     | 39            |

Default GPIO pins can be overridden without a code edit by setting `NTS_ENCODER_A_PIN`, `NTS_ENCODER_B_PIN`, or `NTS_ENCODER_BUTTON_PIN` in the systemd unit's `Environment=` lines. If rotation comes out inverted on a different encoder (clockwise registers as counter-clockwise), swap the values of `NTS_ENCODER_A_PIN` and `NTS_ENCODER_B_PIN`.

My encoder has a pin for 5V but seems to work fine using 3V3 pin instead; important as the screen I will be using occupies both 5V pins.

---

## Install on a Raspberry Pi

Tested on Raspberry Pi OS Lite. Other Raspberry Pi OS variants likely work but are untested.

Two paths: an automated setup script, or the same steps spelled out manually.

### Path A — Automated install

From a fresh Pi (booted, on the network, accessible via SSH):

```sh
sudo apt update && sudo apt install -y git
git clone https://github.com/awhiskin/nts-pi-player.git
cd nts-pi-player
./scripts/setup.sh
```

The script does everything in Path B end-to-end, then plays NTS Channel 1 for a few seconds and asks `Did you hear audio? [y/N]`. If you confirm, it reboots; the kiosk comes up automatically on the attached display.

If you didn't hear audio, it bails with a hint to check audio output (see [Audio output](#audio-output)) and the service status (`systemctl status nts-pi-player`).

### Path B — Manual install

Same steps the script runs, in case you want to inspect or customise:

**1. Install system packages.**

```sh
sudo apt update
sudo apt install -y \
  mpv yt-dlp \
  python3-venv python3-gpiozero python3-lgpio python3-websockets \
  alsa-utils \
  xserver-xorg xinit openbox chromium x11-xserver-utils \
  git
```

**2. Clone the repo.**

```sh
git clone https://github.com/awhiskin/nts-pi-player.git
cd nts-pi-player
```

**3. Create the virtualenv and install Python deps.**

```sh
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements.txt
```

`--system-site-packages` is required so the venv can see the apt-installed `gpiozero` and `lgpio` packages; the lgpio C extension is fragile to install via pip on a Pi, so we let apt own it.

**4. Install and start the systemd unit.**

```sh
sudo tee /etc/systemd/system/nts-pi-player.service >/dev/null <<EOF
[Unit]
Description=NTS Pi Player backend
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER
WorkingDirectory=$PWD
Environment=PATH=$PWD/.venv/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$PWD/.venv/bin/uvicorn backend.app:app --host 0.0.0.0 --port 8000
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now nts-pi-player
```

At this point the app is running. Verify by browsing to `http://<pi-ip>:8000` from another device on the LAN — the keyboard fallback (see [Without an encoder](#without-an-encoder)) lets you play a stream and confirm audio is coming out of the Pi.

**5. Configure boot to console with autologin.**

```sh
sudo raspi-config nonint do_boot_behaviour B2
```

This sets the system to boot to a CLI on tty1 and autologin the current user.

**6. Add the startx hook to `~/.bash_profile`.**

```sh
cat >> ~/.bash_profile <<'EOF'

# nts-pi-player: start X (no cursor) on physical-console login
if [ -z "$DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then
  exec startx -- -nocursor
fi
EOF
```

When the autologin getty drops you onto tty1, this hook replaces the shell with `startx`, bringing up X with no mouse cursor. SSH sessions are unaffected.

**7. Add the openbox autostart kiosk launcher.**

```sh
mkdir -p ~/.config/openbox
cat > ~/.config/openbox/autostart <<'EOF'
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
  http://127.0.0.1:8000/
EOF
```

**8. Reboot.**

```sh
sudo reboot
```

After reboot the Pi autologins, starts X, openbox runs the autostart, and Chromium opens fullscreen against the backend.

---

## Recent Listens

RECENT LISTENS, on the last EXPLORE page next to GENRES, lists the archive episodes played in the past week. An episode counts once its audio starts. Live channels and Infinite Mixtapes aren't recorded. The history lives in `~/.nts-pi-player/recent.db`, and anything older than 7 days is dropped.

`NTS_RECENT_GROUPING` sets the layout:

- `none` (the default): one list of episodes, newest listen first.
- `genre`: genre → subgenre → episodes, each level ordered by your most recent listen. Each genre also has an "All <genre>" list, and episodes with no recognised genre go under "Other".

To change it, add `Environment=NTS_RECENT_GROUPING=genre` to the service (`sudo systemctl edit nts-pi-player`) and restart it.

---

## Audio output

The backend picks the output device itself when it starts (`backend/player.py`), by card *name*. ALSA's default can't be trusted here: it's often pinned by card *number* (e.g. in `~/.asoundrc`), and card numbers change between boots. The order of preference:

1. `NTS_AUDIO_DEVICE`, if set: any mpv `--audio-device` string, e.g. `alsa/plughw:CARD=Headphones,DEV=0`. Set it to `auto` to let mpv choose.
2. An add-on DAC (a HAT such as the Raspberry Pi DAC Pro, or a USB DAC), if one is present.
3. The onboard 3.5mm jack.
4. mpv's own default (anything that isn't a Pi, e.g. a dev laptop).

The chosen device is logged at startup:

```sh
journalctl -u nts-pi-player | grep "audio device"
```

`mpv --audio-device=help` lists the device strings available on the Pi. To set an override, add `Environment=NTS_AUDIO_DEVICE=...` to the service (`sudo systemctl edit nts-pi-player`). The device is chosen once at startup, so restart the service after changing hardware or the override:

```sh
sudo systemctl restart nts-pi-player
```

### DAC maximum level

The app's volume (0–100%) is mpv's software volume. 100% is the full signal, so the loudest the app can go is whatever the DAC's hardware level (its `Digital` control) is set to. Many DACs come up at 0 dB, their full output, which can be very loud. `scripts/setup.sh` asks what to set it to. To check or change it later:

```sh
amixer -c Pro sget Digital                 # current level ("Pro" = the DAC Pro's card name; see `aplay -l`)
amixer -c Pro sset Digital -- -10dB        # set the ceiling to -10 dB (0dB = full output)
sudo alsactl store                         # keep it across reboots
```

Before *raising* the level, turn the app volume down first (e.g. to 25%). Each +10 dB is roughly twice as loud at the same app setting.

## AirPlay

The Pi is also an AirPlay 2 speaker, called "Pi Speakers" by default. Pick it from the AirPlay menu on an iPhone, iPad or Mac.

- **AirPlay takes over.** Starting AirPlay stops NTS completely, as if you'd pressed stop. A second phone can take over from the first.
- **The Pi is just a speaker while receiving.** The screen shows the sender's name and, once the phone sends it, the track title, artist, album and cover art. The knob only wakes the screen. Volume comes from the phone, applied under the DAC maximum level above, so a phone at full volume can't go past it.
- **Afterwards NTS is idle.** About 10 seconds after the phone stops or pauses, the screen returns to Now Playing with nothing loaded. Nothing starts playing on its own. If you play NTS while a phone is still connected but paused, the phone is disconnected first; it may show an error.

`scripts/setup.sh` builds [shairport-sync](https://github.com/mikebrady/shairport-sync) and its timing helper [nqptp](https://github.com/mikebrady/nqptp) from source, because Trixie's package doesn't include AirPlay 2. That takes a few minutes and is skipped on later runs if the pinned versions are already installed. It then writes `/etc/shairport-sync.conf` from `scripts/shairport-sync.conf.in` (re-running setup overwrites local edits). To skip AirPlay entirely:

```sh
NTS_AIRPLAY=0 ./scripts/setup.sh
```

Settings, read each time setup runs:

- `NTS_SPEAKER_NAME`: the name both AirPlay and Spotify show. Default `Pi Speakers`; `%H` uses the Pi's hostname.
- `NTS_AIRPLAY_NAME`: the AirPlay name only, if you want it different. Defaults to `NTS_SPEAKER_NAME`.
- `NTS_AIRPLAY_VOLUME`: the AirPlay volume a phone starts at after the Pi reboots or shairport-sync restarts, from `-30` (quietest) to `0` (loudest). Default `-10`. It always plays under the DAC maximum level above.

```sh
NTS_AIRPLAY_NAME="Kitchen" NTS_AIRPLAY_VOLUME=-15 ./scripts/setup.sh
```

How it fits together: shairport-sync plays straight to the same DAC as the NTS player. Before it starts playing it calls `POST /receiver/airplay/begin` on the backend, which stops mpv and replies once the DAC is free. When the session is over it calls `POST /receiver/airplay/end`. Both endpoints only accept calls from the Pi itself. Track info comes through a pipe at `/run/nts-pi-player/airplay-metadata`, created at boot by `/etc/tmpfiles.d/nts-pi-player-airplay.conf`.

Checking on it:

```sh
systemctl status shairport-sync nqptp
journalctl -u shairport-sync -n 50
journalctl -u nts-pi-player | grep -i -E "airplay|dac"
```

Notes:

- shairport-sync's output device is set from the same card rule as the backend (add-on DAC, else the onboard jack). If you override `NTS_AUDIO_DEVICE`, edit `output_device` in `/etc/shairport-sync.conf` to match, then `sudo systemctl restart shairport-sync`.
- nqptp needs UDP ports 319 and 320. Raspberry Pi OS Lite has no firewall by default; if you add one, open them.
- To turn AirPlay off after installing: `sudo systemctl disable --now shairport-sync nqptp`.

---

## Spotify

The Pi is also a Spotify Connect speaker, called "Pi Speakers" by default. It runs Spotify Soloist, Spotify's official receiver. Anyone on the same Wi-Fi, with a Free or Premium account, sees it in the device list ("Connect to a device") and can play to it.

- **Spotify takes over,** the same way AirPlay does. Picking the Pi in Spotify stops NTS, the screen shows the track and cover art, and the knob only wakes the screen. About 10 seconds after Spotify stops or pauses, the screen returns to Now Playing with nothing loaded. Starting AirPlay while Spotify plays (or the reverse) switches over to the new one.
- **Volume is set from the phone,** applied under the DAC maximum level above (100% in Spotify is that maximum). Each time someone starts playing to the Pi it starts at 25%, or `NTS_SPOTIFY_VOLUME` (0–100).

Soloist needs an API key, once. Create one with a Spotify Premium account at [developer.spotify.com/dashboard/soloist](https://developer.spotify.com/dashboard/soloist). `scripts/setup.sh` asks for it (the input is hidden) the first time, or takes it from `NTS_SOLOIST_API_KEY`. Soloist stores it in its data directory; later runs keep it unless `NTS_SOLOIST_API_KEY` gives a new one. The prompt is the safer way: a key typed on the command line ends up in your shell history.

`scripts/setup.sh` (64-bit Raspberry Pi OS only) downloads Soloist from Spotify and installs it to `/usr/local/bin`. Soloist builds stop working 90 days after they're made, so it updates itself: the `nts-soloist-update.timer` runs `/usr/local/bin/nts-soloist-update` weekly, which installs a new build when Spotify publishes one and restarts Soloist. Soloist only plays through PipeWire, so setup also runs a private PipeWire (`nts-pipewire`) and WirePlumber (`nts-wireplumber`) that drive the same DAC and open it only while Spotify plays. Their config is written from `scripts/soloist-pipewire.conf.in` and `scripts/soloist-wireplumber.conf` (re-running setup overwrites local edits). Soloist runs as the `nts-soloist` systemd service. The name is `NTS_SPEAKER_NAME` (see AirPlay above).

```sh
NTS_SPOTIFY=0 ./scripts/setup.sh           # skip Spotify entirely
NTS_SPOTIFY_VOLUME=40 ./scripts/setup.sh   # start Spotify at 40% instead of 25%
```

Checking on it:

```sh
systemctl status nts-soloist nts-wireplumber nts-pipewire
journalctl -u nts-soloist -n 50
sudo nts-soloist-update   # check for a newer Soloist now
```

To turn Spotify off after installing: `sudo systemctl disable --now nts-soloist nts-wireplumber nts-pipewire nts-soloist-update.timer`.

---

## Without an encoder

If the encoder isn't wired up yet (or you just want to drive the app from a laptop), browse to `http://<pi-ip>:8000` from any device on the LAN. The frontend forwards keyboard input to the backend as encoder events:

| Key                    | Action                                       |
|------------------------|----------------------------------------------|
| `←` / `↑`              | rotate counter-clockwise (previous item/page) |
| `→` / `↓`              | rotate clockwise (next item/page)             |
| `Enter`                | click                                        |
| Hold `Enter` (~500ms)  | long-press (back / mode toggle)              |

This works whether or not a physical encoder is connected.

---

## Development on macOS

Everything except the rotary encoder works on macOS unchanged.

```sh
brew install mpv yt-dlp
python3 -m venv .venv
.venv/bin/pip install fastapi 'uvicorn[standard]'
.venv/bin/uvicorn backend.app:app --reload --host 127.0.0.1 --port 8000
```

Open <http://localhost:8000> in any browser. `--reload` watches the project tree and restarts on file changes. Use the keyboard fallback above; gpiozero is skipped automatically off-Linux.

---

## Native Qt UI (alternative to the Chromium kiosk)

`qtui/` is a native Qt Quick front end that replaces Chromium on the Pi. It speaks the same WebSocket protocol, so the backend, the encoder handling and the browser UI (still handy from a laptop on the LAN) are all unchanged. It renders straight to the display through eglfs/KMS, so there's no X, openbox or browser running.

What it changes compared to the kiosk:

- **GPU-rendered scene graph.** Page slides, row focus and fades are animated on the render thread instead of through DOM layout and paint.
- **Virtualised lists.** Only on-screen rows exist, so a 120-episode deck costs the same as a 10-item one.
- **Artwork decoded at display size** (not full resolution), kept in an on-disk HTTP cache across restarts, with neighbouring rows' artwork prefetched. While the next image decodes, the previous one stays on screen, so the background never flashes to black.

Layout, type scale, colours, gestures and timings are ported from `frontend/style.css` and `carousel.js`. Known differences:

- The CSS `grayscale/contrast/saturate` filters on artwork are skipped, and `brightness(0.75)` on list backgrounds is folded into a darker scrim.
- The chrome bar text uses plain paper colour instead of `mix-blend-mode: difference`.

### Install on the Pi

Requires a Trixie-based Raspberry Pi OS (Debian 13 or later), because Bookworm doesn't package PySide6. Run `setup.sh` first, then:

```sh
./scripts/setup-qt.sh
```

This installs PySide6 and the Qt 6 QML modules from apt, switches boot to console without autologin (so the `startx`/Chromium hook no longer fires) and installs `nts-pi-player-ui.service`. It then reboots.

Useful commands:

```sh
sudo systemctl restart nts-pi-player-ui      # restart the UI
journalctl -u nts-pi-player-ui -f            # logs
```

Rotation and scaling default to the kiosk's current values: `xrandr --rotate left` becomes `NTS_UI_ROTATION=270`, and `--force-device-scale-factor=1.50` becomes `QT_SCALE_FACTOR=1.5`. To change them, add `Environment=` lines to the unit. If the picture comes out upside down, use `NTS_UI_ROTATION=90`.

To go back to Chromium:

```sh
sudo systemctl disable --now nts-pi-player-ui
sudo raspi-config nonint do_boot_behaviour B2 && sudo reboot
```

### Run it on macOS or a desktop

```sh
.venv/bin/pip install PySide6
.venv/bin/uvicorn backend.app:app --reload --host 127.0.0.1 --port 8000   # terminal 1
.venv/bin/python -m qtui.main                                             # terminal 2
```

The window opens at 853×480 (the Pi's logical size). The arrow keys, Enter (tap or hold) and the scroll wheel drive it, just like the browser stub. Set `NTS_BACKEND_WS=ws://<pi-ip>:8000/ws` to point it at the Pi's backend instead.

---

## Runtime state

Saved volume and cached taxonomies (genres, moods) live in `~/.nts-pi-player/`. It's created on first run and safe to delete — anything missing is fetched again on next boot.
