# Spotify via Soloist (replacing go-librespot) — design

Builds on `2026-12-06-spotify-receiver-design.md` (the receiver rules,
generations, per-source track buffers, backstop) and replaces its
go-librespot parts.

## Why

go-librespot (and librespot) log in with Spotify's private "keymaster"
client identity. Since Spotify's August 2026 changes, some accounts are
refused at the login5 step (`INVALID_CREDENTIALS`) even though the phone
hands over the same kind of credential as accounts that work (checked: both
iPhones sent type 1, 146 bytes, Connect 2.13.0). A second Premium account in
the house can't use the speaker. moOde removed librespot for the same reason
and moved to **Spotify Soloist**, Spotify's official headless Connect
receiver. A test on the Pi (Soloist 2.0.0.5) played from the refused account
first time.

## Goals / non-goals / anti-goals

- Goal: any Spotify user on the Wi-Fi can pick "Pi Speakers" and play.
- Goal: everything the go-librespot receiver did stays: last started wins
  between NTS, AirPlay and Spotify; overlay with track, artist, album, cover;
  knob only wakes the screen; backstop back to idle NTS; starting volume
  `NTS_SPOTIFY_VOLUME` (default 25).
- Goal: the Soloist build keeps working past its 90-day expiry without
  anyone touching the Pi.
- Non-goal: moving NTS or AirPlay onto PipeWire. They stay direct-to-DAC.
- Non-goal: lossless/bitrate settings (chosen in the phone's Connect menu).
- Anti-goal: the Soloist binary or the API key in the repo. Spotify forbids
  redistributing the binary; the key belongs to whoever generated it.
- Anti-goal: PipeWire holding the DAC while Spotify isn't playing.

## Facts this relies on (checked on the Pi, Soloist 2.0.0.5)

- Download `https://soloist-builds.spotifycdn.com/soloist_release_arm64.tar.gz`
  (fixed "latest" URL, no manifest). Archive: `soloist`, `CHANGELOG.md`,
  `THIRD_PARTY_LICENSES.txt`. `soloist --version` →
  `soloist 2.0.0.5 build 1796407327 (20261204) (g…) (linux/aarch64)`; the
  `(YYYYMMDD)` is the build date; builds stop 90 days after it (exit 10).
- `soloist setup-api-key --data-dir DIR` reads the key on stdin and stores
  it in the data dir; later runs need no `--api-key`.
- Run: `soloist -n NAME -D DATA -C CACHE -z 200 -i VOL -d NODE -w 127.0.0.1:PORT`.
  Audio only through PipeWire (`-d` = PipeWire node name).
- PipeWire: a private instance with WirePlumber's device monitors disabled
  and one `api.alsa.pcm.sink` on `plughw:CARD=<card>,DEV=0`,
  `session.suspend-timeout-seconds = 1` (moOde's approach). Verified: the
  DAC is free (`/proc/asound/.../status` = closed) ~1 s after a **pause**,
  and after `deactivate`.
- WebSocket API (no auth; bind localhost): on connect it sends the current
  `auth_state {logged_in, is_active, device_name}` and `playback_state`
  (status idle|playing|paused|buffering, item, context, position, volume,
  is_active). Events: `auth_state`, `playback_state`, `playback_changed
  {status}`, `track_changed {item}`, `device_changed {is_active}`,
  `volume_changed`, `position_sync`, … Commands are JSON
  `{"type":"command","command":NAME, ...}` → `command_result`: `get_state`,
  `get_auth_state`, `pause`, `play`, `set_volume {volume}`, `deactivate`, ….
  Verified: `deactivate` → `device_changed {is_active:false}` and the DAC is
  freed.
- Item fields: title `item.decorations.identity.name`; artists
  `item.decorations.creators[].entity.decorations.identity.name`; album
  `item.decorations.parent.entity.decorations.identity.name`; cover
  `item.decorations.visual_identity.cover[] {url, size small|default|large|xlarge}`.
- Volume: at session start the phone sets its own remembered level for the
  device (one iPhone sent 100, the other 50), *before* the first `playing`.
  moOde resets it after the first `playing`.
- Recorded session start (second account taking over after the first had
  been active): `auth_state {logged_in:false}` → `auth_state
  {logged_in:true}` → `device_changed {is_active:true}` (~1.5 s after the
  pick) → `track_changed` → `playback_changed buffering` → `playback_state
  buffering` → `volume_changed` (phone's level) → `playback_changed playing`
  → `playback_state playing`. Skip: `track_changed` → buffering → playing.
  Pause: `playback_changed paused` + `playback_state paused`. A different
  account taking over works with no error (log: logged in as the new user,
  "became active device").

## Approaches considered

1. **Soloist + private PipeWire for Spotify only (chosen).** Official client,
   works for the refused account; PipeWire only ever opens the DAC while
   Soloist plays.
2. Keep go-librespot and wait for upstream. No fix in sight; Spotify is
   closing the route. No.
3. Rust librespot. Same client identity, same refusal (moOde dropped it). No.
4. Move all audio onto PipeWire. Big change to NTS/AirPlay for no gain. No.

## Design

### Backend: `backend/spotify.py` becomes a Soloist client

`SpotifyClient(ws_url_or_port_file, on_event, on_connect, on_disconnect)`:
- Connects to Soloist's WebSocket. The port: we pin it with `-w
  127.0.0.1:3678` (same port as before) so no port file is needed.
- Reconnects every 3 s; `on_connect` after each connect, `on_disconnect`
  when an established connection ends (as today).
- `async command(name, **args) -> bool` sends `{"type":"command",...}`;
  waits ≤1.5 s for the matching `command_result` (or `error`), best-effort.
  `pause()`, `deactivate()`, `set_volume(n)`.
- No HTTP. `status()`/`has_session()` replaced by state the client keeps
  from events: `active: bool`, `status: str` (idle/playing/paused/buffering).

### App mapping (replaces the go-librespot table)

| Soloist event | action |
|---|---|
| `is_active` becomes true (`device_changed`/`auth_state`/`playback_state`) | `receiver_begin("spotify")`; arm backstop (nothing may play) |
| `playback_state`/`playback_changed` status `playing` or `buffering` | `receiver_begin("spotify")` (cancels backstop); on the first `playing` of a session set volume to `NTS_SPOTIFY_VOLUME` |
| status `paused` or `idle` | if Spotify in charge: arm backstop |
| `is_active` becomes false | `receiver_end("spotify")`; clear buffer |
| `track_changed` / `playback_state.item` | Spotify buffer ← title/artist/album/uri; cover: `large` size (640 px) URL, else `default` (≈300 px), fetched as today |

- "Ending a lingering Spotify session" (NTS play, AirPlay begin, the old
  `_end_spotify_session`) becomes `deactivate`. `has_session()` becomes "the
  client's last known `active`".
- The busy-DAC reload path goes: PipeWire opens the DAC only when Soloist
  plays; begin on `is_active` frees it first. If PipeWire still finds it
  busy, the builder verifies what Soloist reports and handles it (see
  "Left to the builder").
- On connect: the snapshot events drive the same table (active+playing →
  begin; not active → end if Spotify was in charge).
- The starting volume: Soloist's `-i` sets it, but the phone bumps it to
  100 at playback start, so the app sends `set_volume NTS_SPOTIFY_VOLUME`
  once per session, on the first `playing` after `is_active` went true.
  The value reaches the backend through the unit's environment
  (`NTS_SPOTIFY_VOLUME`).
- DAC owner name for Spotify becomes `pipewire` (the process that opens the
  DAC), used by `wait_dac_free(allow=...)` and `_release_receivers_for_nts`.

### Install (`setup.sh` Spotify step, rewritten)

- `NTS_SPOTIFY=0` skips; arm64 only; Trixie (glibc 2.41).
- Remove go-librespot if present: stop/disable the service, delete the unit,
  `/usr/local/bin/go-librespot`, its marker and `/var/lib/nts-pi-player/go-librespot`.
- `apt install --no-install-recommends pipewire pipewire-bin wireplumber`.
- API key: from `NTS_SOLOIST_API_KEY`, else prompt (hidden input) if no key
  is stored yet; stored via `soloist setup-api-key` into the data dir; never
  written elsewhere or logged. Re-runs keep the stored key unless a new one
  is given.
- `/usr/local/bin/nts-soloist-update`: downloads the latest tarball into a
  temp dir, compares `--version` with the installed one, installs with
  `install -m 755` and restarts `nts-soloist` if newer. Run by setup and by
  a weekly systemd timer (`nts-soloist-update.timer`, `Persistent=true`).
  Never redistributes; downloads from Spotify on the Pi.
- Services (app user, `SupplementaryGroups=audio`,
  `RuntimeDirectory=nts-soloist` as `XDG_RUNTIME_DIR`, config under
  `/var/lib/nts-pi-player/soloist/config` as `XDG_CONFIG_HOME`):
  `nts-pipewire.service` (pipewire), `nts-wireplumber.service`,
  `nts-soloist.service` (`soloist -n NAME -D /var/lib/nts-pi-player/soloist/data
  -C /var/cache/nts-pi-player/soloist -z 200 -i VOL -d nts_dac -w 127.0.0.1:3678`),
  `Restart=on-failure`, ordered pipewire → wireplumber → soloist. The PipeWire
  and WirePlumber config files come from `scripts/` templates
  (`@AUDIO_DEVICE@`).
- The distro's per-user PipeWire must not grab the DAC: its
  `monitor.alsa` would only act in a user session, which the Pi doesn't run;
  the builder confirms nothing else connects (and masks the global user
  units if needed).
- README Spotify section rewritten (official Spotify receiver; API key once;
  updates itself; logs: `journalctl -u nts-soloist`).

## Testing

- Unit: event mapping table, volume-once-per-session, deactivate on NTS play
  and AirPlay begin, connect snapshot sync, disconnect backstop, item field
  parsing (cover size choice), command/command_result handling with a local
  `websockets` server.
- Pi: both accounts play; NTS ↔ Spotify ↔ AirPlay hand-overs; pause frees
  the DAC within ~1 s; 25 % start; update script no-op when current.

## Left to the builder

- What Soloist/PipeWire do if the DAC is busy when playback starts (test on
  the Pi with NTS playing), and whether a retry (`pause`+`play`) is needed.
- The event sequence when the phone *leaves* (picks another device, or
  the app closes): expect `device_changed {is_active:false}`; verify.
