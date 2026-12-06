# Spotify Connect receiver — design

## Intent

The Pi should also be a Spotify Connect speaker. Anyone on the Wi-Fi with
Spotify Premium picks it from the Spotify app's device list and it plays
from their account, like any smart speaker. It follows the rules the
AirPlay receiver already set (see
`docs/superpowers/specs/2026-12-06-airplay-receiver-design.md`):

- whichever source started last wins: Spotify, AirPlay and NTS kick each
  other off;
- while Spotify plays the Pi is just a speaker: the screen shows what's
  playing, the knob only wakes the screen;
- when Spotify is over, NTS is idle with nothing loaded.

## Goals / non-goals / anti-goals

- Goal: the Pi appears as a Spotify Connect device to anyone on the LAN
  (zeroconf login; no fixed account).
- Goal: Spotify starting stops NTS completely, or stops AirPlay (drops the
  session).
- Goal: AirPlay starting, or NTS being played, stops Spotify (the phone is
  disconnected, so the speaker is free to pick again).
- Goal: the overlay shows `SPOTIFY`, track title, artists, album and cover
  art.
- Goal: Spotify paused or stopped for `RECEIVER_PAUSE_END_SECONDS` (10 s,
  shared with AirPlay) → back to NTS, idle; Spotify resuming after that
  takes over again.
- Non-goal: a fixed paired account / `device_auth`. (Known go-librespot bug
  #458: zeroconf login from the *Android* Spotify app currently fails;
  iPhone and desktop work. Accepted by the user.)
- Non-goal: PipeWire / Spotify Soloist (decided: stay direct-to-DAC).
- Non-goal: controlling Spotify from the knob.
- Anti-goal: two programs fighting over the DAC, or a "device busy" that
  leaves Spotify silently paused.
- Anti-goal: Spotify volume going past the DAC ceiling.
- Anti-goal: NTS starting by itself after Spotify ends.

## Constraints and facts this relies on

go-librespot **v0.10.7** (2026-11-18), checked in its source:

- Prebuilt `go-librespot_linux_arm64.tar.gz` (binary + README). Needs only
  `libasound2t64` on Trixie.
- Config dir via `--config_dir`; holds `config.yml`, `state.json`
  (credentials, last volume), `lockfile`.
- ALSA: the PCM is **closed on pause** (`snd_pcm_close`), reopened on
  resume, closed at track end and on `/player/stop`. It never retries a
  busy device:
  - a busy device on **load** emits `playback_error` (`stage: "load"`).
    The stream was never set, so `POST /player/resume` can't recover it
    ("no primary stream"); recovery is a reload with
    `POST /player/play {"uri": <context_uri>, "skip_to_uri": <track uri>}`.
  - a busy device on **resume** emits *no event* (the error goes back to
    the phone only) and Spotify sits paused. So the design makes sure a
    Spotify session never survives another source taking over (below):
    resume-while-busy can't happen.
  - `playback_error` stages are `load`, `playback`, `session` only.
- No pre-play hook. Integration is the HTTP API (bind `localhost`, we use
  port `3678`) and the `/events` WebSocket: `{"type": ..., "data": ...}`
  with types `active`, `inactive`, `metadata`, `will_play`, `playing`,
  `paused`, `not_playing`, `stopped`, `playback_error`, `volume`, … .
  `metadata.data`: `name`, `artist_names[]`, `album_name`,
  `album_cover_url`, `duration`, … .
- `POST /player/pause` (releases the DAC, keeps the session),
  `POST /player/resume`, `POST /player/stop` ("stop playback and
  disconnect session": closes output, goes inactive, logs out the zeroconf
  user). `GET /status` → 204 when there's no session.
- Spotify volume: software, persisted in `state.json`. With no
  `mixer_device` it never touches the DAC's `Digital` control, so it stays
  under the ceiling.
- Premium required (the user has it).

Existing code: `backend/receiver.py` (`ReceiverState`, `dac_status`,
`wait_dac_free(card, held_by=...)`, `drop_airplay_session`), `backend/app.py`
(`receiver_begin`/`receiver_end`, AirPlay-specific today; input lock;
`_handle_play` drop-before-play), both UIs' overlay (already label
`source` generically: non-airplay sources show `source.upper()`).

## Approaches considered

1. **Backend follows go-librespot's `/events` WebSocket (chosen).** The
   only way go-librespot announces play/pause/stop and track info.
2. Poll `GET /status`. Slower (up to the poll interval), misses
   transitions, more load. No.
3. MPRIS over D-Bus. Less detail than `/events`, and adds a D-Bus client
   dependency. No.

## Design

### One receiver state, several sources

`receiver_state.source` becomes `None | "airplay" | "spotify"`.
`receiver_begin(source)` / `receiver_end(source)` take the source.

- `receiver_begin(source)`:
  - same source already in charge → as today (wait for an in-flight
    hand-over, else return);
  - otherwise: bump `receiver_generation`, set `source`, then hand over:
    stop *everything else* that could hold or want the DAC —
    - NTS: `player.stop()`, `_reset_now_playing()`, `push_now_playing()`
      (as today);
    - AirPlay, when the new source isn't AirPlay and the previous source
      was AirPlay *or* the DAC owner is `shairport-sync`:
      `drop_airplay_session()`;
    - Spotify, when the new source isn't Spotify: `spotify.stop()` if
      `spotify.has_session()` — whatever the previous source was, so a
      paused Spotify session never survives (it would otherwise hit the
      silent resume-while-busy failure later);
  - wake the screen, broadcast, then wait for the DAC (below).
- **Generations.** Every begin bumps `receiver_generation`. A hand-over
  task captures its generation and, before every action that could take
  the DAC (Spotify resume/reload), checks the source and generation are
  still its own; otherwise it stops. A newer source doesn't wait for an
  older source's hand-over — it does its own (all steps are idempotent).
- `receiver_end(source)`: only acts if `source` is the one in charge
  (an AirPlay end hook arriving after Spotify took over must not hand the
  Pi back to NTS). Then as today.

The AirPlay endpoints call `receiver_begin("airplay")` /
`receiver_end("airplay")`. The pause backstop and its resume logic are
shared: a pause/resume event carries its source, and only the source in
charge arms or cancels the backstop.

Metadata: **one track buffer per source.** `ReceiverState` keeps
`tracks: dict[str, TrackInfo]` (`client`, `title`, `artist`, `album`,
`art`, `art_type`, `art_version`) and the displayed fields are those of
the source in charge. Each source's items always go to its own buffer
(AirPlay metadata often arrives before `pbeg`; Spotify's may arrive
before or after `active`), so begin never clears anything and a lingering
session can't paint over the other source. A buffer is cleared when that
source's session ends (AirPlay end/DropSession, Spotify `inactive` /
`stop()`). The artwork URL carries the source and version
(`/receiver/artwork?v=<source>-<n>`); the endpoint serves the art of the
source in charge. The `receiver` WS message format is unchanged.

### Knowing the DAC is free, by owner name

`wait_dac_free(..., held_by=pid)` becomes
`wait_dac_free(card, timeout=1.5, interval=0.05, proc_root=..., allow=set[str])`:
return when the DAC is free, or its owner's program name is in `allow`.
`dac_owner_name(card)` → "mpv", "shairport-sync", "go-librespot" or
`None`. `owner_pid` may be the *thread* that opened the PCM, and threads
can be renamed, so the name is that of the thread's process: read
`Tgid:` from `/proc/<owner_pid>/status`, then `/proc/<tgid>/comm`.
- AirPlay begin: `allow={"shairport-sync"}` (resume after backstop: AirPlay
  itself holds it — don't wait).
- Spotify begin: `allow={"go-librespot"}`.
- `_handle_play` (NTS): if the DAC is busy and the owner isn't `mpv`, ask
  *that owner* to let go (`shairport-sync` → DropSession,
  `go-librespot` → `spotify.stop()`, unknown → both, best-effort), then
  `wait_dac_free(allow={"mpv"})`.
This replaces the pid comparison (`owner != player.pid`), which only knew
"mpv or not".

### Spotify client (`backend/spotify.py`, new)

`SpotifyClient(base_url="http://127.0.0.1:3678", on_event=..., on_connect=..., on_disconnect=...)`:
- `start()` / `async close()` — a task that connects to
  `ws://127.0.0.1:3678/events` (the `websockets` package already installed
  with uvicorn; `websockets.asyncio.client`, present in 15.x on the Pi and
  17.x on the Mac), calls `on_connect()` after each (re)connect, forwards
  each parsed message to `on_event(type, data)`, calls `on_disconnect()`
  when an established connection ends (not on a failed attempt), and
  reconnects every 3 s on failure or close. Not on a Pi / not installed: never connects.
- `async pause()`, `async stop()`, `async play(uri, skip_to_uri)` →
  `POST /player/...` (stdlib `urllib.request` in `asyncio.to_thread`,
  1.5 s timeout, best-effort: return bool, log failures).
- `async status() -> Optional[dict]` → `GET /status` JSON, None on 204 or
  error. `has_session()` = `status() is not None`.

**Sync on (re)connect** (`on_connect`): `/events` doesn't replay state,
so after a backend restart or reconnect the app calls `status()`. If
there's a session that's playing (`not paused and not stopped`): treat as
`playing` (begin "spotify"); paused or stopped while Spotify is in charge:
arm the backstop; in any case load `status.track` and the top-level
`status.context_uri` into the Spotify buffer. No session (`None`, e.g.
go-librespot restarted): `receiver_end("spotify")` and clear the Spotify
buffer. **On disconnect** (`on_disconnect`): if Spotify is in charge, arm
the backstop, since an `inactive` may never arrive.

App handling of events (`on_spotify_event(type, data)`):

| event | action |
|-------|--------|
| `active` | someone picked the Pi in Spotify: `receiver_begin("spotify")` *now*, before anything loads, so the DAC is normally free by the time go-librespot opens it; then arm the Spotify backstop (nothing may follow: nothing queued, or the load fails) |
| `will_play`, `playing` | remember the event's `context_uri` in the Spotify buffer; `receiver_begin("spotify")` (no-op if already); cancel Spotify backstop |
| `playback_error`, `stage == "load"`, message mentions busy | `receiver_begin("spotify")` and arm the Spotify backstop (cancelled by the reload's `will_play`/`playing`), then — if this hand-over's generation is still current — reload once: `spotify.play(context_uri, skip_to_uri=uri)` using the track/context the event or the Spotify buffer named |
| `paused`, `not_playing`, `stopped` | if Spotify in charge: arm the backstop |
| `inactive` | `receiver_end("spotify")`; clear the Spotify buffer |
| `metadata` | Spotify buffer: title = `name`, artist = `", ".join(artist_names)`, album = `album_name`, remember `uri` (go-librespot's metadata has no `context_uri`); art: fetch `album_cover_url` (thread, 3 s timeout) into the buffer; broadcast if Spotify in charge |

Beginning on `active` means selecting the Pi in Spotify stops NTS even
before play is pressed; that's the user's intent, and it closes the busy
race for the normal case.

### NTS playing while Spotify still has a session

`_handle_play`: besides the DAC check, if `spotify.has_session()` → call
`spotify.stop()` so the phone is disconnected (paused Spotify doesn't hold
the DAC, so the DAC check alone wouldn't catch it). Skipped quickly when
go-librespot isn't running (connection refused).

### Hook timeout

AirPlay begin can now include ending a Spotify session (≤1.5 s) and the
DAC wait (≤1.5 s). The hooks' `curl -m 5` becomes `-m 10` in
`shairport-sync.conf.in` so the hook never gives up before the backend
replies.

### UI

No new UI. Both overlays already show `source.upper()` ("SPOTIFY") as the
eyebrow. `client` stays empty for Spotify (zeroconf usernames are opaque
ids), so the eyebrow is just `SPOTIFY` and the headline is the track; before
metadata arrives the headline is `SPOTIFY`.

### Install (`setup.sh`, new step after AirPlay)

- `NTS_SPOTIFY=0` skips it.
- Speaker name: a new `NTS_SPEAKER_NAME` (default `Pi Speakers`) used by
  both receivers; `NTS_AIRPLAY_NAME` still overrides it for AirPlay. `%H`
  → the capitalised hostname (go-librespot doesn't expand `%H`, so
  setup.sh does).
- `apt install libasound2t64 avahi-daemon`.
- Download `go-librespot_linux_arm64.tar.gz` for tag `v0.10.7` from the
  GitHub release, verify a SHA-256 pinned in setup.sh, install the binary
  to `/usr/local/bin/go-librespot`. Skip if `go-librespot --version` (or
  the installed file's hash) already matches.
- Config dir `/var/lib/nts-pi-player/go-librespot` owned by the app user;
  `config.yml` rendered from `scripts/go-librespot.yml.in` every run:
  `device_name`, `device_type: speaker`, `audio_backend: alsa`,
  `audio_device: plughw:CARD=<card>,DEV=0` (same card rule as AirPlay),
  `mixer_device: ''`, `bitrate: 320`, `zeroconf_enabled: true`,
  `zeroconf_backend: avahi`, `credentials: {type: zeroconf, zeroconf:
  {persist_credentials: false}}`, `server: {enabled: true, address:
  localhost, port: 3678}`.
- `go-librespot.service` running as the app user (already in `audio`),
  `Restart=on-failure`, after `network-online.target sound.target
  avahi-daemon.service`. Enable + restart, then restart the backend.
- README: a "Spotify" section (how to use it, Premium needed, the Android
  caveat, the settings, logs, how to turn it off).

## Testing

- Unit tests with go-librespot mocked: event handling table above,
  receiver-to-receiver hand-overs in both directions (Spotify→AirPlay,
  AirPlay→Spotify, NTS→Spotify, Spotify→NTS), `receiver_end` from a source
  not in charge is ignored, busy-error → resume, metadata routing per
  source, `wait_dac_free(allow=...)` by owner name.
- `SpotifyClient` against a local `websockets` test server (events,
  reconnect) and a stub HTTP server (pause/resume/stop/has_session).
- On the Pi: a manual checklist (Spotify while NTS plays; AirPlay while
  Spotify plays and vice versa; NTS play while Spotify paused; 40 s pause;
  check `/proc/asound/Pro/pcm0p/sub0/status` owner names).

## Left to the builder

- Exact SHA-256 of the v0.10.7 arm64 tarball (download and hash it).
- Which fields `playback_error` carries (track/context URI); if none, use
  the last `metadata` event or `status()`.
