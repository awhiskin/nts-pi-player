# Spotify via Soloist Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace go-librespot with Spotify Soloist (official receiver, private PipeWire to the DAC) while keeping every receiver behaviour.

**Architecture:** `backend/spotify.py` becomes a Soloist WebSocket client that keeps the device's `active`/`status` from events; `app.py` maps Soloist events onto the existing `receiver_begin/end`, backstop and track buffer. `setup.sh` installs PipeWire + WirePlumber + Soloist as three services, a weekly updater, and removes go-librespot.

**Tech Stack:** Python asyncio, `websockets` (`websockets.asyncio.client`/`.server`, 15.x on Pi, 17.x on Mac), unittest; bash, systemd, PipeWire 1.x, WirePlumber 0.5.

**Spec:** `docs/superpowers/specs/2026-12-06-spotify-soloist-design.md` (builds on `2026-12-06-spotify-receiver-design.md`).

## Global Constraints

- Soloist WS on `127.0.0.1:3678` (`-w 127.0.0.1:3678`); messages JSON; commands `{"type":"command","command":NAME, ...args}` answered by `{"type":"command_result","command":NAME}` or `{"type":"error",...}`.
- Command timeout 1.5 s, best-effort (bool, logged). WS reconnect every 3 s. Cover fetch 3 s.
- Starting volume `NTS_SPOTIFY_VOLUME` (0–100, default 25) applied once per session on the first `playing` after `is_active` became true.
- Spotify's DAC owner program name is `pipewire`.
- Spotify cover: the `size == "default"` entry of `item.decorations.visual_identity.cover`, else the first.
- No Soloist binary or API key in the repo or logs. Downloads from `https://soloist-builds.spotifycdn.com/soloist_release_arm64.tar.gz` on the Pi only.
- WS `receiver` message format unchanged. Receiver rules (generations, per-source buffers, backstop `RECEIVER_PAUSE_END_SECONDS`) unchanged.
- No git commits (user's standing rule); leave changes in the working tree on branch `spotify-soloist`.
- Tests: `.venv/bin/python -m unittest` green.

## Review Focus

1. Second account picking the device while the first is logged in: `auth_state logged_in:false` then `true`, then `device_changed is_active:true` → one begin, buffer replaced by the new track, no end in between (Task 2 `test_account_switch_does_not_end`).
2. Phone's remembered volume arrives before `playing`; reset happens after it, once per session, never on later `playing` (pause/resume, skips) (Task 2 `test_volume_reset_once_per_session`).
3. NTS play / AirPlay begin while Spotify is active-but-paused → `deactivate` sent (Task 2 `test_nts_play_deactivates_paused_spotify`).
4. Backend restart mid-playback → connect snapshot (`auth_state is_active:true` + `playback_state playing`) re-begins without resetting the volume (Task 2 `test_connect_snapshot_playing_begins_without_volume_reset`).
5. Soloist down (connection refused) → `active` false, commands return False fast, NTS unaffected (Task 1 `test_no_server_is_quiet`, Task 2 `test_soloist_absent_nts_plays`).

---

### Task 1: Soloist client (`backend/spotify.py`)

**Files:** Modify (rewrite) `backend/spotify.py`; rewrite `tests/test_spotify.py`.

**Interfaces — Produces:**
- `class SpotifyClient(url: str = "ws://127.0.0.1:3678", on_event=..., on_connect=None, on_disconnect=None, retry: float = 3.0, timeout: float = 1.5)`:
  - `start()`, `async close()` — as today (reconnect loop; `on_connect()` after each connect; `on_disconnect()` only when an established connection ends; handler exceptions logged).
  - Every received JSON message `m` with a `type` → updates state, then `await on_event(m["type"], m)` (the whole message, not a `data` sub-dict). `command_result`/`error` messages also resolve pending commands and are still forwarded.
  - State: `active: bool` (from `is_active` in `auth_state`/`device_changed`/`playback_state`; False while disconnected), `status: str` ("" while disconnected; from `playback_state.status` / `playback_changed.status`).
  - `async command(name: str, **args) -> bool` — send `{"type":"command","command":name, **args}` if connected; True on `command_result` for `name` within `timeout`, False on `error`, timeout or not connected. Concurrent commands of the same name resolve in order.
  - `async pause() / deactivate() -> bool`; `async set_volume(volume: int) -> bool` (`set_volume`, `volume=`).
  - `has_session()` removed; callers use `client.active`.
- Keep module-level `fetch_bytes(url, timeout=3.0, limit=...)` (http/https only) unchanged.
- No HTTP API code remains.

- [ ] **Step 1: tests** (`IsolatedAsyncioTestCase`, local `websockets.asyncio.server.serve` on 127.0.0.1:0):
  - `test_events_forwarded_and_state_tracked`: server sends `{"type":"auth_state","logged_in":true,"is_active":true}`, `{"type":"playback_state","status":"playing","is_active":true}` → `on_event` got both types with full dicts; `client.active is True`, `client.status == "playing"`.
  - `test_device_changed_inactive_clears_active`; `test_playback_changed_updates_status`.
  - `test_command_round_trip`: server replies `{"type":"command_result","command":"deactivate"}` to a `deactivate` command → `await client.deactivate()` True; server received exactly `{"type":"command","command":"deactivate"}`.
  - `test_set_volume_sends_volume`: payload `{"type":"command","command":"set_volume","volume":25}`.
  - `test_command_error_returns_false` (server replies `{"type":"error","command":"pause","message":"x"}`); `test_command_timeout_returns_false` (no reply, timeout 0.1).
  - `test_reconnect_calls_on_connect_again_and_disconnect` (server closes; `on_disconnect` awaited once, `on_connect` twice; `active` False after close).
  - `test_no_server_is_quiet`: closed port → no exception, `command()` False within 0.2 s, `active` False.
  - keep the existing `fetch_bytes` tests.
- [ ] **Step 2:** `.venv/bin/python -m unittest tests.test_spotify -v` → FAIL. **Step 3:** implement. **Step 4:** PASS.

### Task 2: App mapping (`backend/app.py`, `backend/receiver.py`)

**Files:** Modify `backend/app.py`, `backend/receiver.py`; rewrite `tests/test_app_spotify.py`; update `tests/test_app_receiver.py`, `tests/test_receiver.py` where they use go-librespot shapes.

**Interfaces — Consumes:** Task 1 `SpotifyClient` (`active`, `status`, `deactivate`, `set_volume`, events as whole dicts). **Produces:**
- `receiver.py`: `ReceiverState.set_spotify_item(item: dict) -> Optional[str]` — fills the Spotify buffer from a Soloist item (title, artists joined ", ", album, `uri`) and returns the chosen cover URL (or None). Remove `set_spotify_metadata`; drop `context_uri` from `TrackInfo` if nothing else uses it.
- `app.py`:
  - `RECEIVER_OWNER["spotify"] = "pipewire"`; `_release_receivers_for_nts` treats owner `pipewire` as Spotify.
  - `SPOTIFY_START_VOLUME = int(os.getenv("NTS_SPOTIFY_VOLUME", "25"))` clamped 0–100.
  - `_end_spotify_session()` → `await spotify.deactivate()` + `receiver_state.clear("spotify")`; "has a session" checks → `spotify.active`.
  - `on_spotify_event(type_, msg)` per the spec table: `is_active` true (any of `auth_state`/`device_changed`/`playback_state` with `is_active` True while Spotify isn't yet in charge) → `receiver_begin("spotify")` + arm backstop, and mark the session as needing a volume reset; `playback_state`/`playback_changed` status `playing`/`buffering` → `receiver_begin("spotify")`; on `playing` with the reset pending → `spotify.set_volume(SPOTIFY_START_VOLUME)` and clear the flag; status `paused`/`idle` while Spotify in charge → arm backstop; `is_active` False → `receiver_end("spotify")` + clear buffer; `track_changed`/`playback_state` with `item` → `set_spotify_item` + cover fetch (existing art task logic, uri check) + push if in charge.
  - `on_spotify_connect()`: no HTTP; the snapshot messages arrive as events. It only clears the "volume reset pending" flag (a reconnect must not reset the volume mid-session) — the snapshot's `is_active` drives begin/end via `on_spotify_event`; if the snapshot says inactive while Spotify is in charge → end.
  - `on_spotify_disconnect()`: unchanged (arm backstop if in charge).
  - Remove the busy-reload path (`_reload_after_busy`, `_is_busy_load_error`, `_spotify_reloaded_generation`) and `_apply_spotify_track`'s go-librespot shape.
  - `spotify = SpotifyClient(url="ws://127.0.0.1:3678", ...)`.
- [ ] **Step 1: tests** in `tests/test_app_spotify.py` (fake `spotify` with `active`, `status` attrs and AsyncMock `deactivate`, `set_volume`, `pause`; real `on_spotify_event`): Review Focus 1–5 tests named above, plus `test_active_begins_and_stops_nts`, `test_paused_arms_backstop_then_playing_cancels`, `test_inactive_ends_and_clears`, `test_track_changed_fills_buffer_and_fetches_default_cover` (item fixture copied from the spec's field paths: title "Be With Me", two artists → "A, B", album, cover list small/default/large → `default` url fetched), `test_skip_does_not_reset_volume`, `test_airplay_begin_deactivates_active_spotify`, `test_owner_pipewire_released_for_nts`. Update other tests' go-librespot fixtures accordingly.
- [ ] **Step 2:** FAIL. **Step 3:** implement. **Step 4:** full suite PASS.

### Task 3: Install, update, docs

**Files:** Create `scripts/soloist-pipewire.conf.in`, `scripts/soloist-wireplumber.conf`, `scripts/nts-soloist-update`; modify `scripts/setup.sh`, `README.md`; delete `scripts/go-librespot.yml.in`.

**Interfaces / values:**
- PipeWire template (`@AUDIO_DEVICE@` = `plughw:CARD=<card>,DEV=0`, same card rule): `context.properties { default.clock.rate = 44100; default.clock.allowed-rates = [ 44100 48000 ] }`; one `adapter` object `api.alsa.pcm.sink`, `node.name = nts_dac`, `media.class = Audio/Sink`, `api.alsa.path = "@AUDIO_DEVICE@"`, 2 ch FL FR, `session.suspend-timeout-seconds = 1`. WirePlumber: `wireplumber.profiles.main` with `monitor.alsa`, `monitor.alsa-midi`, `monitor.bluez`, `monitor.bluez.midi`, `monitor.v4l2`, `monitor.libcamera` all `disabled`. (These are exactly the files that worked in the Pi test at `~/soloist-spike/run/config`.)
- Paths: data `/var/lib/nts-pi-player/soloist/data`, config root `/var/lib/nts-pi-player/soloist/config` (`pipewire/pipewire.conf.d/nts.conf`, `wireplumber/wireplumber.conf.d/nts.conf`), cache `/var/cache/nts-pi-player/soloist`, runtime `/run/nts-soloist` (shared by the three services: each unit sets `Environment=XDG_RUNTIME_DIR=/run/nts-soloist XDG_CONFIG_HOME=/var/lib/nts-pi-player/soloist/config XDG_STATE_HOME=/var/lib/nts-pi-player/soloist/state`; `nts-pipewire.service` owns `RuntimeDirectory=nts-soloist` with `RuntimeDirectoryPreserve=yes`). All run as the app user with `SupplementaryGroups=audio`.
- Units: `nts-pipewire.service` (`ExecStart=/usr/bin/pipewire`), `nts-wireplumber.service` (`After/Requires=nts-pipewire`, `ExecStart=/usr/bin/wireplumber`), `nts-soloist.service` (`After/Requires=nts-wireplumber network-online.target`, `ExecStart=/usr/local/bin/soloist -n "<name>" -D <data> -C <cache> -z 200 -i <vol> -d nts_dac -w 127.0.0.1:3678`, `Restart=on-failure`, `RestartSec=5`, and `RestartPreventExitStatus=10` so an expired build doesn't loop). `nts-pi-player.service` gets `Environment=NTS_SPOTIFY_VOLUME=<vol>`.
- `scripts/nts-soloist-update` (installed to `/usr/local/bin`, run as root): download to `mktemp -d` (trap cleanup), extract only `soloist`, compare `soloist --version` field 2 with the installed one; if different (or none installed) `install -m 755` and `systemctl try-restart nts-soloist`; print what it did. `nts-soloist-update.timer`: `OnCalendar=weekly`, `RandomizedDelaySec=6h`, `Persistent=true`, plus `.service` (`Type=oneshot`).
- API key: `NTS_SOLOIST_API_KEY` env, else if `<data>/` has no stored key yet (check: a marker file `<data>/.nts-key-set` written after a successful `setup-api-key`), prompt with `read -rs`. Feed via stdin to `sudo -u <user> soloist setup-api-key --data-dir <data>`. Never echo it. Skip the prompt if already set and no env given.
- Remove go-librespot: if its unit exists → `disable --now`, delete unit, binary, marker, `/var/lib/nts-pi-player/go-librespot`; `daemon-reload`.
- Keep `NTS_SPOTIFY=0`, arm64-only check, `NTS_SPEAKER_NAME`/`%H` naming, `NTS_SPOTIFY_VOLUME` validation; final summary line updated.
- README "Spotify": official Spotify receiver (Soloist); anyone on the Wi-Fi (Free or Premium) can play; one-time API key from developer.spotify.com/dashboard/soloist (Premium account), `NTS_SOLOIST_API_KEY`; updates itself weekly (builds expire after 90 days); volume line; logs `journalctl -u nts-soloist`; off: `sudo systemctl disable --now nts-soloist nts-wireplumber nts-pipewire`. Remove the Android caveat and go-librespot text.
- [ ] **Step 1:** write files. **Step 2:** `bash -n` on setup.sh and the update script; render both templates with the default card in the scratchpad and diff them against the Pi-tested files (copy from `~/soloist-spike/run/config` via `ssh awhiskin@192.168.20.33`); `grep -n go-librespot` over scripts/ and README.md returns nothing outside the removal block.
