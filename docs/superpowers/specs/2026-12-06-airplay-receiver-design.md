# AirPlay receiver — design

## Intent

The Pi should also work as an AirPlay speaker. Someone picks it from the
AirPlay menu on a phone or Mac, and the Pi plays whatever they send. While
it's doing that it is just a speaker: the knob and screen don't control
anything. When the phone stops, the Pi goes back to the NTS player, idle.

This is the first of two receivers. Spotify Connect comes later, with the
same rules (whichever source started last wins, NTS is the fallback). The
design keeps the receiver-handling code general enough for a second
receiver to slot in, but builds only AirPlay.

## Goals / non-goals / anti-goals

- Goal: the Pi shows up as an AirPlay 2 speaker and plays through the same
  DAC as NTS.
- Goal: starting AirPlay stops NTS completely (as if stop was pressed).
- Goal: a second AirPlay sender can take over from the first (AirPlay 2
  always allows this; nothing to configure).
- Goal: when AirPlay ends, NTS is idle with nothing loaded. Nothing starts
  playing on its own.
- Goal: while receiving, the screen shows an AirPlay notice, and encoder /
  touch / keyboard input does nothing except wake the screen.
- Goal (phase 2): the notice shows the track title, artist, album and cover
  art sent by the phone.
- Non-goal: Spotify Connect (later project).
- Non-goal: PipeWire. Audio stays direct-to-DAC through ALSA (decided with
  the user; revisit if Spotify Soloist is chosen later).
- Non-goal: controlling AirPlay playback (skip, pause, volume) from the
  Pi's knob. The phone is the remote.
- Anti-goal: NTS starting to play by itself after AirPlay ends.
- Anti-goal: both mpv and shairport-sync trying to open the DAC at once
  ("device busy", or AirPlay silently failing).
- Anti-goal: AirPlay volume going past the DAC ceiling set in `setup.sh`.

## Constraints

- Raspberry Pi OS Lite, Trixie (Debian 13), arm64. No PipeWire or
  PulseAudio.
- mpv opens `alsa/plughw:CARD=<dac>,DEV=0` directly
  (`backend/player.py:pick_audio_device`). A raw ALSA hw device has one
  owner at a time.
- mpv runs `--idle`. With no file loaded it does not hold the audio device;
  after `stop` the device is released.
- The DAC's `Digital` control is the volume ceiling set by `setup.sh`
  step 9. Nothing else should move it.
- The backend (`nts-pi-player.service`) runs as the login user, binds
  `0.0.0.0:8000`.
- Two UIs speak the same WebSocket protocol: the native Qt UI
  (`qtui/qml/Main.qml`, the one on the Pi's screen) and the browser UI
  (`frontend/carousel.js`, Chromium kiosk or a laptop on the LAN).
- Encoder input is broadcast by the backend (`on_encoder_event`) and
  interpreted by each UI. The backend doesn't know what a click means.

## Approaches considered

### Audio path

1. **Direct to the DAC, hand over the device (chosen).** shairport-sync uses
   its ALSA backend on the same DAC. Before it opens the device it runs a
   hook that asks our backend to stop mpv, and waits for that hook. No new
   audio stack.
2. **Move everything to PipeWire.** Solves device sharing in general and
   suits Spotify Soloist, but means running a per-user sound server on a
   kiosk and is the riskiest part of the whole receiver project. Deferred
   until Spotify actually needs it.
3. **ALSA `dmix`.** Lets both open the device at once, but forces a fixed
   sample rate and we'd still need the handover logic, so it buys nothing.

### How shairport-sync tells the backend

1. **Session hooks call a localhost HTTP endpoint (chosen).**
   shairport-sync runs a command before play begins and after its active
   state ends. The "before" hook can block shairport-sync until it returns,
   which is the only reliable way to guarantee mpv has let go of the DAC
   first.
2. **Backend watches shairport-sync's D-Bus / metadata events.** No
   blocking, so mpv and shairport-sync could race for the DAC. The metadata
   stream is still used in phase 2, but only for display.

### How NTS drops a lingering AirPlay session

1. **D-Bus call to shairport-sync (chosen).** shairport-sync is built from
   source with its D-Bus interface; a small policy file lets the app user
   call it.
2. **Restart the shairport-sync service.** Works, but takes the speaker
   off the network for a few seconds and needs a sudo rule.

## Design

### Receiver states

The backend tracks one value, `receiver`: `None` (NTS is in charge) or
`"airplay"` (AirPlay is in charge). Spotify will later add `"spotify"`.

```
            airplay begin                 airplay end
  NTS  ─────────────────────▶  AIRPLAY  ─────────────────▶  NTS (idle)
 (any state)  stop mpv,                  receiver = None,
              reset now_playing,         broadcast
              receiver = "airplay",
              broadcast
```

- **Begin** (`POST /receiver/airplay/begin`): stop mpv, reset now_playing
  to idle (same as the `stop` message: `player.stop()`,
  `_reset_now_playing()`, `push_now_playing()`), set `receiver =
  "airplay"`, wake the screen (`dimmer.on_activity()`), broadcast. Returns
  only once the DAC is actually free (see "Knowing the DAC is free"), with
  a 2 s cap.
  Idempotent: a begin while already in AirPlay (second sender taking over)
  just returns 200.
- **End** (`POST /receiver/airplay/end`): set `receiver = None`, broadcast.
  NTS stays idle. Idempotent.

"End" is when shairport-sync leaves its *active state*: play has ended and
no new play started within `active_state_timeout` (set to 30 s). A short
pause on the phone therefore keeps the AirPlay screen up; a long one (or a
disconnect) hands the Pi back.

### The hooks

Facts this relies on (shairport-sync 5.6.3 source, checked):

- Hooks are `exec`'d, not run through a shell: arguments work, but no
  `$VARS`, no PATH lookup, no pipes. Use full paths.
- `wait_for_completion = "yes"` makes every hook block. The
  before-play hook runs before the ALSA device is opened (player.c:
  `command_start()` runs before `prepare()`; the device opens on the first
  `play()`), so blocking on it guarantees mpv has let go first.
- The active-exit hook runs on a timer thread after
  `active_state_timeout` and doesn't block anything.
- The client name is *not* passed to hooks; it comes from metadata.

The hook commands are `curl` calls to the backend on `127.0.0.1:8000`:

- `run_this_before_play_begins` →
  `/usr/bin/curl -fsS -m 5 -X POST http://127.0.0.1:8000/receiver/airplay/begin`.
  The 5 s timeout means a dead backend delays AirPlay by at most 5 s
  rather than blocking it.
- `run_this_after_exiting_active_state` →
  `/usr/bin/curl -fsS -m 5 -X POST http://127.0.0.1:8000/receiver/airplay/end`.
- `wait_for_completion = "yes"`, `active_state_timeout = 30.0`.

Begin is on *play begins*, not on entering the active state, because the
device is opened per play. Calling begin on every play is harmless
(idempotent) and covers a phone resuming after the user played NTS in
between (see "NTS kicking a lingering AirPlay session").

### Knowing the DAC is free

Neither mpv's `stop` reply nor `busctl` returning means the other program
has closed ALSA yet. So both handovers poll the kernel's view of the
device instead: `/proc/asound/<card>/pcm0p/sub0/status` reads `closed` when
nobody has it open, and otherwise includes `owner_pid : N`. (`<card>` is
the `CARD=` id from `pick_audio_device()`; `/proc/asound/<id>` is a
symlink to `cardN`.)

- `dac_status()` → `"free"`, `("busy", owner_pid)` or `"unknown"` (no
  /proc file: not a Pi, `NTS_AUDIO_DEVICE=auto`, or an unparsable
  override). `"unknown"` means "don't wait, don't drop": dev machines and
  odd setups behave exactly as today.
- `wait_dac_free(timeout)` polls every 50 ms until free or timeout. On
  timeout it logs and carries on.
- `Player.pid` exposes mpv's pid so the backend can tell "mpv has it" from
  "someone else has it".

### Races with an NTS play in flight

`_handle_play` can spend seconds resolving a URL (yt-dlp) before calling
`player.play()`. If AirPlay begins during that window, the play must not
go ahead afterwards (mpv would fail to open the DAC, or worse, grab it
between AirPlay plays). So `_handle_play` runs, in order:

1. resolve the URL (as today);
2. if the DAC is busy and its owner isn't mpv → drop the AirPlay session
   and `wait_dac_free(2 s)` (next section);
3. **re-check `receiver` immediately before `player.play()`** and abandon
   the play if a receiver is in charge (begin already reset now_playing to
   idle). A begin that lands during step 2 therefore wins.
Auto-advance (`_advance_queue`) goes through `_handle_play` and is covered
by the same check; begin also clears the queue via `_reset_now_playing()`.

### Pause on the phone

On an AirPlay 2 pause, shairport-sync only flushes the ALSA device; it
keeps it open while the session stays connected. Whether the active state
times out during a long pause isn't confirmed from the source. So the
backend also treats "paused for 30 s" (metadata `paus` with no `prsm` or
`pbeg` within 30 s) as end, as a backstop. After that, NTS is idle and
interactive, but the DAC may still be held by the paused session — which
is why NTS drops the session before playing (next section).

If the phone resumes after the backstop has ended AirPlay, no begin hook
fires (play never ended). So metadata `prsm` or `pbeg` while `receiver` is
None also runs begin (the same idempotent routine, minus the HTTP reply).
mpv can't be playing at that point — the session would have been dropped
— so this only brings the overlay and lock back.

The endpoints only accept requests from loopback (`request.client.host`
in `127.0.0.1`/`::1`); anything else gets 403. The backend listens on the
LAN, and these endpoints shouldn't be callable from it.

### Input lock while receiving

While `receiver` is set, the backend ignores these WebSocket messages:
`play`, `pause`, `resume`, `stop`, `set_volume`. Encoder events (GPIO,
and WebSocket `encoder` messages, which already go through
`on_encoder_event`) still call `dimmer.on_activity()` — so any knob turn
or key press wakes the screen — but aren't broadcast, so neither UI
navigates. The lock lives in `on_encoder_event`.

Touch: neither UI handles touch gestures today (input is the encoder, or
its keyboard/wheel stand-ins, which go through the backend). The overlay
still swallows pointer events so nothing underneath can be clicked;
touching it does nothing. `request_deck` and `ready` still work, so the UIs keep their
data fresh underneath the notice.

Doing the lock in the backend means both UIs, and any LAN browser, are
locked the same way without each re-implementing it.

### NTS kicking a lingering AirPlay session

After AirPlay ends, the phone may still be connected with playback paused,
holding the DAC. When the user plays NTS, the backend first asks
shairport-sync to drop the session, then calls `player.play()`:

```
busctl call org.gnome.ShairportSync /org/gnome/ShairportSync org.gnome.ShairportSync DropSession
```

(system bus; the installed policy `/etc/dbus-1/system.d/shairport-sync-dbus.conf`
lets any user call methods, so no extra policy file is needed). It runs
through `asyncio.create_subprocess_exec` with a 3 s timeout. It is
best-effort: on any failure (no busctl, service not running, timeout) it's
logged and NTS plays anyway. It's attempted only when `dac_status()`
says the DAC is busy and the owner isn't mpv — so no flag to lose on a
backend restart, and dev laptops and normal NTS use (DAC free, or held by
mpv) pay nothing. After the call, `wait_dac_free(2 s)`. The phone may show the drop as
an error; that's expected.

If the phone later presses play, the begin hook fires and AirPlay takes
over again — the "they can kick each other off" behaviour the user asked
for.

### Screen while receiving

A new message type, sent on every change and to each newly connected
client right after `now_playing`:

```json
{"type": "receiver", "source": "airplay", "client": "Andrew's iPhone",
 "title": "", "artist": "", "album": "", "artwork": null}
```

`source: null` means NTS is in charge; the other fields are then empty.

Phase 1 fills `source` and, once the metadata reader has seen `snam`, `client`
(empty until then; the overlay then shows just AIRPLAY). Phase 2 fills the rest.

Both UIs draw a full-screen overlay above everything (chrome included)
when `source` is set:

Phase 1:
```
┌──────────────────────────┐
│                          │
│         AIRPLAY          │
│                          │
│     ANDREW'S IPHONE      │
│                          │
└──────────────────────────┘
```

Phase 2 (cover art fills the background like Now Playing's passive mode,
text over a dark scrim, matching NowPlayingPage styling):
```
┌──────────────────────────┐
│ [cover art, full bleed]  │
│                          │
│ AIRPLAY · ANDREW'S IPHONE│
│ TRACK TITLE              │
│ ARTIST — ALBUM           │
└──────────────────────────┘
```

When `source` goes back to null the overlay fades out, and the UI resets
to the Now Playing page in passive mode (`goToTopLevel()`), which is idle.

The screen dims on its normal idle timer while receiving.

### Metadata reader (phase 1: client name and pause; phase 2: track info)

shairport-sync (built `--with-metadata`) writes items to a FIFO,
`/tmp/shairport-sync-metadata` (mode 0666). It opens the FIFO
non-blocking and discards items when nobody is reading, so a dead backend
never blocks playback. Format (metadata/pipe.c):

```
<item><type>636f7265</type><code>6d696e6d</code><length>12</length>
<data encoding="base64">...</data></item>
```

`type`/`code` are four-char codes in hex; `<data>` is present only when
length > 0. Items can be split across reads, so the reader buffers and
parses complete `<item>…</item>` blocks.

The backend reads it from asyncio: open `O_RDONLY | O_NONBLOCK`,
`loop.add_reader`, reopen if the FIFO doesn't exist yet or the writer
closes it (EOF) — retry every few seconds. Not on a Pi: the reader simply
never finds the FIFO and does nothing.

Codes used:

| type | code | meaning | phase |
|------|------|---------|-------|
| ssnc | snam | client name ("Andrew's iPhone") | 1 |
| ssnc | paus / prsm | paused / resumed (pause backstop) | 1 |
| ssnc | pbeg / pend | play begin / end | 1 (cancels pause backstop) |
| core | minm | title | 2 |
| core | asar | artist | 2 |
| core | asal | album | 2 |
| ssnc | PICT | cover art bytes (JPEG/PNG; empty = none) | 2 |
| ssnc | mdst / mden | metadata bundle start / end | 2 (broadcast once per bundle) |

Phase 2: cover art bytes are kept in memory and served at
`GET /receiver/artwork?v=<n>` with the right content type, where `n` is a
counter bumped per image, so both UIs load it as a plain image URL (no
base64 over the WebSocket). Title/artist/album are broadcast at `mden`
(or immediately when they arrive outside a bundle). All track fields and
the art are cleared on end, and when `snam` names a different client (a
new sender took over). They are *not* cleared on begin, because the phone
often sends metadata before `pbeg`: metadata that arrives while `receiver`
is None is remembered but not broadcast until begin.

### Volume

shairport-sync uses its own software volume (no `mixer_control_name`), so
the phone's volume slider scales below the DAC's `Digital` ceiling and
never moves it. The app's own volume (mpv) is untouched.

### Install (`setup.sh`)

Trixie's `shairport-sync` package is 4.3.7 *without* AirPlay 2, and nqptp
isn't packaged for trixie, so both are built from source. A new step,
after the DAC step and before the smoke test:

- apt build deps (BUILD.md): `build-essential git autoconf automake libtool
  libpopt-dev libconfig-dev libasound2-dev avahi-daemon
  libavahi-client-dev libssl-dev libsoxr-dev libplist-dev libsodium-dev
  uuid-dev libgcrypt-dev xxd libplist-utils libavutil-dev libavcodec-dev
  libavformat-dev systemd-dev libglib2.0-dev` (the last for
  `gdbus-codegen`), plus `curl` for the hooks.
- nqptp tag `1.2.9`: `autoreconf -fi && ./configure
  --with-systemd-startup && make && sudo make install`, `systemctl enable
  --now nqptp`.
- shairport-sync tag `5.6.3`: `autoreconf -fi && ./configure
  --sysconfdir=/etc --with-alsa --with-soxr --with-avahi
  --with-ssl=openssl --with-systemd-startup --with-airplay-2
  --with-dbus-interface --with-metadata && make && sudo make install`.
  `make install` creates the `shairport-sync` user (in `audio`), the
  system unit, and the D-Bus policy, and won't overwrite an existing
  `/etc/shairport-sync.conf`.
- Sources are cloned to `~/.cache/nts-pi-player/src/` and the build is
  skipped when `shairport-sync -V` already reports the pinned version and
  contains `AirPlay2` (and likewise `nqptp -V`).
- `setup.sh` always (re)writes `/etc/shairport-sync.conf` from a template
  in the repo (`scripts/shairport-sync.conf.in`), since `make install`
  leaves an existing one alone:
  - `general.name = "%H"` (hostname, capitalised)
  - `alsa.output_device = "plughw:CARD=<card>,DEV=0"`, `<card>` picked the
    same way as the backend: the first non-built-in card, else
    `Headphones` (`plughw` like mpv, so odd sample formats still work)
  - no `mixer_control_name` (software volume, under the `Digital` ceiling)
  - `disable_standby_mode = "never"` (default; releases the DAC between
    sessions)
  - the `sessioncontrol` hooks and timeout above
  - `metadata = { enabled = "yes"; include_cover_art = "yes"; pipe_name =
    "/tmp/shairport-sync-metadata"; };`
- `systemctl enable --now shairport-sync` (restart if already running so a
  new config/version takes effect; restart nqptp first after an nqptp
  upgrade).
- Opt-out: `NTS_AIRPLAY=0 ./scripts/setup.sh` skips the step.
- If a firewall is in use, UDP 319/320 must be open (nqptp). Raspberry Pi
  OS Lite has none by default; mention it in the README only.

README gets a short "AirPlay" section: what it does, the name it shows up
as, how to check it (`systemctl status shairport-sync`, `journalctl -u
shairport-sync`), and how to turn it off.

### Device overrides

`setup.sh` writes shairport-sync's `output_device` from the same card
rule as the backend. If `NTS_AUDIO_DEVICE` is overridden later, the user
must edit `/etc/shairport-sync.conf` to match; the README says so.

## Code layout

- `backend/receiver.py` (new): receiver state, the shairport-sync D-Bus
  drop, the metadata FIFO reader and parser. No FastAPI imports; app.py
  wires it up.
- `scripts/shairport-sync.conf.in` (new): config template rendered by
  `setup.sh`.
- `backend/app.py`: the two POST endpoints, artwork GET, input lock in
  `handle_message` and `on_encoder_event`, receiver message on connect,
  drop-before-play in `_handle_play`.
- `qtui/qml/Store.qml`: `receiver` property.
- `qtui/qml/ReceiverOverlay.qml` (new), shown from `Main.qml`.
- `frontend/carousel.js` + `style.css`: same overlay.
- `scripts/setup.sh`, `README.md`.
- `tests/test_receiver.py` (new): begin/end transitions, idempotency,
  input lock, loopback-only, drop-before-play, metadata parsing.

## Testing

- Unit tests (stdlib `unittest`, like the existing suite) for everything in
  `backend/receiver.py` and the app wiring, with mpv, busctl and the FIFO
  mocked. The metadata parser is tested against hand-built item strings,
  including items split across reads and a PICT item.
- Nothing here can be tested against a real shairport-sync from the dev
  Mac; on-device testing is a manual checklist in the plan (AirPlay from
  an iPhone while NTS plays; second phone takes over; long pause; NTS
  play after pause; reboot).

## Left to the builder

- Exact overlay styling, within the existing Theme / style.css language.
