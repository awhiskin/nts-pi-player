# Spotify Connect Receiver Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add Spotify Connect (go-librespot, zeroconf, direct-to-DAC) as a second receiver alongside AirPlay, with last-started-wins hand-overs between NTS, AirPlay and Spotify.

**Architecture:** The receiver state becomes multi-source (`None | "airplay" | "spotify"`) with one track buffer per source and a generation counter for hand-overs. A new `backend/spotify.py` client follows go-librespot's `/events` WebSocket and drives its HTTP API; `app.py` maps events to begin/end. DAC ownership is identified by program name via `/proc`.

**Tech Stack:** Python 3 asyncio / FastAPI / stdlib unittest; `websockets` (already installed: 17.x Mac, 15.x Pi; use `websockets.asyncio.client` / `websockets.asyncio.server`); bash; go-librespot v0.10.7.

**Spec:** `docs/superpowers/specs/2026-12-06-spotify-receiver-design.md` (builds on `docs/superpowers/specs/2026-12-06-airplay-receiver-design.md`)

## Global Constraints

- Audio stays ALSA direct-to-DAC; go-librespot `mixer_device: ''` (software volume).
- go-librespot tag `v0.10.7`, asset `go-librespot_linux_arm64.tar.gz`; API `http://127.0.0.1:3678`, events `ws://127.0.0.1:3678/events`.
- Spotify HTTP calls: 1.5 s timeout, best-effort (bool / None, logged). Cover-art fetch: 3 s. WS reconnect every 3 s.
- `wait_dac_free` default timeout 1.5 s, poll 0.05 s.
- Pause backstop stays `RECEIVER_PAUSE_END_SECONDS = 30.0`, shared by both receivers.
- AirPlay hook `curl -m 10` (was 5).
- WS `receiver` message format unchanged: `{"type","source","client","title","artist","album","artwork"}`; artwork URL now `/receiver/artwork?v=<source>-<n>`.
- Not on a Pi / daemons absent: everything no-ops, NTS unchanged.
- Tests: `.venv/bin/python -m unittest` must stay green (104 today + new).
- Commits: the user's standing rule is no `git commit` without an explicit ask — implementers do NOT commit; changes stay in the working tree on branch `spotify-receiver`.

## Review Focus

1. Spotify selected while NTS plays → `active` begins the hand-over before any load; NTS stops; DAC freed (Task 4 test `test_active_begins_spotify_and_stops_nts`).
2. AirPlay starts while a *paused* Spotify session lingers (source already None after backstop) → Spotify session is stopped (Task 3 test `test_airplay_begin_stops_lingering_spotify_session`).
3. An older hand-over finishing after a newer source began must not reload/resume Spotify (Task 4 test `test_stale_spotify_reload_skipped_after_airplay_takes_over`).
4. Backend restarted mid-Spotify-playback → on connect, status sync re-locks and shows the track (Task 4 test `test_connect_sync_begins_when_playing`).
5. AirPlay `end` hook arriving after Spotify took over → ignored (Task 3 test `test_end_from_source_not_in_charge_is_ignored`).

---

### Task 1: Multi-source receiver state + DAC owner names

**Files:**
- Modify: `backend/receiver.py`
- Test: `tests/test_receiver.py` (update existing `ReceiverStateTests` / `DacStatusTests` to the new API)

**Interfaces:**
- Produces:
  - `dac_owner_name(card: Optional[str], proc_root: Path = PROC_ASOUND, proc: Path = Path("/proc")) -> Optional[str]` — `None` when free/unknown; else read `owner_pid` via `dac_status`, read `Tgid:` from `<proc>/<owner_pid>/status`, return `<proc>/<tgid>/comm` stripped. If the status file is missing, fall back to `<proc>/<owner_pid>/comm`; if that's missing too, `None`.
  - `wait_dac_free(card, timeout: float = 1.5, interval: float = 0.05, proc_root: Path = PROC_ASOUND, allow: frozenset[str] = frozenset(), proc: Path = Path("/proc")) -> bool` — True when free/unknown or owner name ∈ `allow`; False on timeout. **`held_by` is removed.**
  - `@dataclass TrackInfo`: `client: str = ""`, `title: str = ""`, `artist: str = ""`, `album: str = ""`, `art: Optional[bytes] = None`, `art_type: str = ""`, `art_version: int = 0`, plus Spotify-only `uri: str = ""`, `context_uri: str = ""`.
  - `ReceiverState`:
    - `source: Optional[str]`, `generation: int` (starts 0), `tracks: dict[str, TrackInfo]` (keys `"airplay"`, `"spotify"`, created up front).
    - `display() -> TrackInfo` — `tracks[source]` if source else an empty `TrackInfo()`.
    - `message() -> dict` — fields from `display()`; `artwork` = `f"/receiver/artwork?v={source}-{art_version}"` when `display().art`, else None.
    - `clear(source: str) -> None` — replace `tracks[source]` with a fresh `TrackInfo` but keep `art_version` monotonic (new = old + 1 if old art existed, else old) so URLs never repeat.
    - `handle_item(type_, code, data) -> Optional[str]` — unchanged semantics (resume/pause/changed/None) but writes into `tracks["airplay"]` (snam new client clears that buffer's track fields; PICT bumps its `art_version`).
    - `set_spotify_metadata(data: dict) -> None` — `title=data.get("name","")`, `artist=", ".join(data.get("artist_names") or [])`, `album=data.get("album_name","")`, `uri`, `context_uri` from data.
    - `set_art(source: str, data: Optional[bytes]) -> None` — sets art/art_type (png if `\x89PNG`, else jpeg) and bumps `art_version`; None/empty clears art.
  - `clear_track()` and the flat `client/title/...` attributes on `ReceiverState` are removed (callers move to `tracks[...]`/`display()`/`clear(...)`).

- [ ] **Step 1: Update/write failing tests** in `tests/test_receiver.py`:
  - Port existing `ReceiverStateTests` to read `s.tracks["airplay"].title` etc. (behaviour unchanged).
  - `test_message_shows_source_in_charge`: airplay buffer title "A", spotify buffer title "S"; `source="spotify"` → `message()["title"] == "S"`; `source=None` → `""`.
  - `test_artwork_url_carries_source`: `set_art("spotify", b"\xff\xd8x")`, `source="spotify"` → `message()["artwork"] == "/receiver/artwork?v=spotify-1"`.
  - `test_clear_keeps_art_version_monotonic`: set_art twice (v=2), `clear("spotify")`, set_art again → URL ends `spotify-4` (2→3 on clear, 3→4 on set).
  - `test_set_spotify_metadata`: `{"name":"T","artist_names":["A","B"],"album_name":"L","uri":"spotify:track:1","context_uri":"spotify:album:2"}` → title "T", artist "A, B", album "L", uri/context_uri set.
  - `test_airplay_items_go_to_airplay_buffer_only`: `handle_item("core","minm",b"X")` → spotify buffer title stays "".
  - `DacStatusTests`: replace the two `held_by` tests with `test_owner_name_via_tgid` (status `owner_pid : 200`; `<proc>/200/status` has `Tgid:\t100`; `<proc>/100/comm` = `mpv\n` → `"mpv"`), `test_owner_name_falls_back_to_comm` (no status file; `<proc>/200/comm`=`go-librespot`), `test_wait_allow_returns_for_allowed_owner` (owner name shairport-sync, `allow={"shairport-sync"}` → True immediately), `test_wait_allow_times_out_for_other_owner` (owner mpv, allow {"shairport-sync"}, timeout 0.1 → False).
- [ ] **Step 2:** `.venv/bin/python -m unittest tests.test_receiver -v` → FAIL.
- [ ] **Step 3:** Implement in `backend/receiver.py`.
- [ ] **Step 4:** `.venv/bin/python -m unittest tests.test_receiver` → PASS. (`tests.test_app_receiver` will break until Task 3 — expected; note it, don't fix app.py here.)

### Task 2: Spotify client

**Files:**
- Create: `backend/spotify.py`
- Test: `tests/test_spotify.py`

**Interfaces:**
- Produces: `class SpotifyClient(base_url: str = "http://127.0.0.1:3678", on_event: Callable[[str, dict], Awaitable[None]] = ..., on_connect: Optional[Callable[[], Awaitable[None]]] = None, retry: float = 3.0, timeout: float = 1.5)`:
  - `start() -> None`, `async close() -> None` — events task: connect to `ws` URL derived from base_url + `/events`; after connect await `on_connect()`; for each text frame `json.loads` → `await on_event(msg["type"], msg.get("data") or {})` (handler exceptions logged, not raised; bad JSON skipped); on any error/close sleep `retry` and reconnect; never raises out.
  - `async status() -> Optional[dict]` — GET `/status`; dict on 200 with JSON body; None on 204, error, timeout.
  - `async has_session() -> bool` — `await status() is not None`.
  - `async pause() -> bool`, `async stop() -> bool` — POST `/player/pause`, `/player/stop`; True on 2xx.
  - `async play(uri: str, skip_to_uri: Optional[str] = None) -> bool` — POST `/player/play` JSON `{"uri": uri, "skip_to_uri": skip_to_uri}` (omit key when None).
  - HTTP via `urllib.request` in `asyncio.to_thread`, `timeout` seconds.
  - `async fetch_bytes(url: str, timeout: float = 3.0, limit: int = 5_000_000) -> Optional[bytes]` — module-level helper for cover art (https), None on any failure or > limit.

- [ ] **Step 1: Failing tests** (`IsolatedAsyncioTestCase`):
  - Events: start a `websockets.asyncio.server.serve` on 127.0.0.1:0 that sends `{"type":"active","data":{}}` and `{"type":"metadata","data":{"name":"T"}}` then closes; client with `retry=0.05` → `on_event` got `("active",{})`, `("metadata",{"name":"T"})`; `on_connect` awaited ≥1; after the server closes and a new connection is accepted, `on_connect` awaited again (reconnect).
  - `test_no_server_is_quiet`: base_url to a closed port, start, sleep 0.2, close → no exception, no events.
  - HTTP: a stub `http.server` in a thread on 127.0.0.1:0 recording method/path/body: `pause()`→True, POST `/player/pause`; `stop()`→POST `/player/stop`; `play("spotify:album:2","spotify:track:1")` → body `{"uri":"spotify:album:2","skip_to_uri":"spotify:track:1"}`; `status()` → dict when 200 JSON; None when 204; `has_session()` False on 204.
  - `test_http_failure_returns_false_or_none`: closed port → `pause()` False, `status()` None.
- [ ] **Step 2:** `.venv/bin/python -m unittest tests.test_spotify -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** → PASS.

### Task 3: Generalise the receiver hand-over in app.py

**Files:**
- Modify: `backend/app.py`, `scripts/shairport-sync.conf.in` (both hooks `-m 5` → `-m 10`)
- Test: `tests/test_app_receiver.py` (update existing tests to the new signatures; add new)

**Interfaces:**
- Consumes: Task 1 (`ReceiverState`, `dac_owner_name`, `wait_dac_free(allow=...)`), Task 2 (`SpotifyClient` — app holds a module-level `spotify = SpotifyClient(on_event=on_spotify_event, on_connect=on_spotify_connect)`; in this task `on_spotify_event`/`on_spotify_connect` may be stubs that Task 4 fills).
- Produces:
  - `async receiver_begin(source: str) -> None` — as spec "One receiver state, several sources": same source → await in-flight hand-over (shielded) and return; else `generation += 1`, `source = new`, cancel backstop, create the hand-over task `_hand_over_to_receiver(source, generation)` and await it (shielded).
  - `async _hand_over_to_receiver(source: str, generation: int) -> None` — `player.stop()`, `_reset_now_playing()`, `push_now_playing()`; if `source != "airplay"` and (previous source was `"airplay"` or `dac_owner_name(AUDIO_CARD) == "shairport-sync"`) → `drop_airplay_session()`; if `source != "spotify"` and `await spotify.has_session()` → `await spotify.stop()` and `receiver_state.clear("spotify")`; `dimmer.on_activity()`; `push_receiver()`; `wait_dac_free(AUDIO_CARD, allow=frozenset({OWNER[source]}))` with `OWNER = {"airplay": "shairport-sync", "spotify": "go-librespot"}`.
  - `async receiver_end(source: str) -> None` — no-op unless `receiver_state.source == source`; then cancel backstop, `source=None`, `clear(source)`, push.
  - Backstop: `_arm_receiver_pause_end(source)` / `_cancel_receiver_pause_end()`; the runner calls `receiver_end(source)` (so a backstop armed for one source can't end another).
  - AirPlay endpoints → `receiver_begin("airplay")` / `receiver_end("airplay")`; `on_metadata_item` resume → `receiver_begin("airplay")` only if source is None (unchanged rule); pause arms backstop only if source == "airplay"; "changed" pushes only if source == "airplay".
  - `/receiver/artwork` serves `receiver_state.display().art` / `.art_type`.
  - `_handle_play`: after the existing post-resolve receiver check: `owner = dac_owner_name(AUDIO_CARD)`; if `owner == "shairport-sync"` → drop AirPlay; if `owner == "go-librespot"` → `spotify.stop()`; if owner is another non-None name that isn't `"mpv"` → both, best-effort; independent of the DAC: if `await spotify.has_session()` → `spotify.stop()` + `clear("spotify")`; then if anything was stopped `wait_dac_free(AUDIO_CARD, allow=frozenset({"mpv"}))`; then the existing receiver re-check and `player.play`.
  - Remove `dac_status` / `player.pid` use from app.py where replaced.

- [ ] **Step 1: Update failing tests** in `tests/test_app_receiver.py`: patch `app.spotify` with a fake (`has_session`, `stop`, `pause`, `play`, `status` as AsyncMocks; `has_session` default False) and `app.dac_owner_name` (default None) instead of `dac_status`; existing tests call `receiver_begin("airplay")` / `receiver_end("airplay")`; the "drop foreign session" tests use owner names (`"shairport-sync"` → drop; `"mpv"`/None → no drop; `"go-librespot"` → `spotify.stop`). New:
  - `test_end_from_source_not_in_charge_is_ignored` (Review Focus 5): begin spotify, `receiver_end("airplay")` → source stays "spotify".
  - `test_airplay_begin_stops_lingering_spotify_session` (Review Focus 2): source None, `spotify.has_session` → True; `receiver_begin("airplay")` → `spotify.stop` awaited.
  - `test_spotify_begin_drops_airplay`: begin airplay, then begin spotify → `drop_airplay_session` awaited; source "spotify"; `wait_dac_free` last called with `allow=frozenset({"go-librespot"})`.
  - `test_begin_bumps_generation`: two different-source begins → generation +2.
  - `test_nts_play_stops_spotify_session`: `has_session` True → `spotify.stop` awaited before `player.play`.
  - `test_backstop_for_airplay_does_not_end_spotify`: arm airplay backstop (patched to 0.01 s), then begin spotify before it fires → after 0.05 s source still "spotify".
- [ ] **Step 2:** `.venv/bin/python -m unittest tests.test_app_receiver -v` → FAIL.
- [ ] **Step 3:** Implement; update the hook timeouts in `scripts/shairport-sync.conf.in`.
- [ ] **Step 4:** `.venv/bin/python -m unittest` → all PASS.

### Task 4: Spotify events → receiver

**Files:**
- Modify: `backend/app.py`
- Test: `tests/test_app_spotify.py` (new; reuse the fakes pattern from `tests/test_app_receiver.py`)

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces:
  - `async on_spotify_event(type_: str, data: dict) -> None` per the spec's event table:
    - `active` → `receiver_begin("spotify")`.
    - `will_play`, `playing` → cancel backstop if source is spotify; `receiver_begin("spotify")`.
    - `playback_error`: if `data.get("stage") == "load"` and "busy" in `str(data.get("message","")).lower()` → `gen` = result generation after `await receiver_begin("spotify")`; if `receiver_state.source == "spotify" and receiver_state.generation == gen` → `spotify.play(context_uri or uri, skip_to_uri=uri)` using `data`'s `uri`/`context_uri` if present, else the Spotify buffer's; reload at most once per generation.
    - `paused`, `not_playing`, `stopped` → if source == "spotify": arm backstop for "spotify".
    - `inactive` → `receiver_end("spotify")`, `clear("spotify")`.
    - `metadata` → `set_spotify_metadata(data)`; if `album_cover_url` → `asyncio.create_task` fetch via `fetch_bytes` then `set_art("spotify", bytes)` and push if source == "spotify" (ignore results for a stale uri: only apply if the buffer's `uri` still equals the uri fetched for); push now if source == "spotify".
  - `async on_spotify_connect() -> None` — `st = await spotify.status()`; if st: `set_spotify_metadata(st.get("track") or {})` (+ art fetch as above); if `not st.get("paused") and not st.get("stopped")` → `receiver_begin("spotify")`.
  - `lifespan`: `spotify.start()` after the metadata reader; `await spotify.close()` on shutdown.

- [ ] **Step 1: Failing tests** in `tests/test_app_spotify.py`:
  - `test_active_begins_spotify_and_stops_nts` (Review Focus 1): NTS playing → `on_spotify_event("active", {})` → `player.stop` awaited, source "spotify", NTS idle.
  - `test_playing_after_backstop_relocks`: spotify begin, `paused` → backstop (0.01 s) ends → `playing` → source "spotify".
  - `test_paused_then_playing_cancels_backstop` (0.05 s backstop; `playing` before it fires → still "spotify").
  - `test_inactive_ends_and_clears`: metadata then `inactive` → source None, spotify buffer title "".
  - `test_busy_load_error_reloads_once`: `playback_error {"stage":"load","message":"Device or resource busy","uri":"spotify:track:1","context_uri":"spotify:album:2"}` → `spotify.play` awaited once with `("spotify:album:2", skip_to_uri="spotify:track:1")`; a second identical event in the same generation → still once.
  - `test_busy_load_error_uses_buffer_uris_when_event_has_none`.
  - `test_non_busy_error_ignored`: `{"stage":"load","message":"track unavailable"}` → no play, no begin.
  - `test_stale_spotify_reload_skipped_after_airplay_takes_over` (Review Focus 3): make `wait_dac_free` block on an Event during the Spotify hand-over; fire the busy load error; meanwhile `receiver_begin("airplay")`; release → `spotify.play` not awaited, source "airplay".
  - `test_metadata_broadcast_only_while_spotify_in_charge`: source None → no receiver broadcast; source spotify → broadcast with title.
  - `test_cover_art_fetched_and_served`: patch `fetch_bytes` → `b"\xff\xd8img"`; metadata with `album_cover_url` → after drain, `receiver_artwork()` returns the bytes while source "spotify".
  - `test_connect_sync_begins_when_playing` (Review Focus 4): `spotify.status` → `{"paused": False, "stopped": False, "track": {"name":"T"}}` → source "spotify", title "T".
  - `test_connect_sync_paused_only_loads_metadata`: paused → source None, buffer title set.
- [ ] **Step 2:** `.venv/bin/python -m unittest tests.test_app_spotify -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `.venv/bin/python -m unittest` → all PASS.

### Task 5: Install, config, docs

**Files:**
- Create: `scripts/go-librespot.yml.in`
- Modify: `scripts/setup.sh` (new step after the AirPlay step, before the smoke test; renumber headings), `README.md` (new "Spotify" section after "AirPlay"; update AirPlay name docs for `NTS_SPEAKER_NAME`)

**Interfaces:**
- Template placeholders: `@DEVICE_NAME@`, `@AUDIO_DEVICE@`. Content per spec "Install": `device_name`, `device_type: speaker`, `audio_backend: alsa`, `audio_device`, `mixer_device: ''`, `bitrate: 320`, `zeroconf_enabled: true`, `zeroconf_backend: avahi`, `credentials: {type: zeroconf, zeroconf: {persist_credentials: false}}`, `server: {enabled: true, address: localhost, port: 3678}`. YAML-quote the name (double quotes; names with `"` or `\` are already rejected by setup.sh).
- setup.sh:
  - `NTS_SPEAKER_NAME` (default `Pi Speakers`); `NTS_AIRPLAY_NAME` defaults to `${NTS_SPEAKER_NAME}` (keep its existing validation; apply the same `"`/`\` validation to the speaker name). Spotify name = speaker name, with `%H` replaced by the capitalised hostname.
  - `NTS_SPOTIFY=0` skips the step.
  - `apt install -y libasound2t64 avahi-daemon`.
  - Download `https://github.com/devgianlu/go-librespot/releases/download/v0.10.7/go-librespot_linux_arm64.tar.gz` to a temp dir, verify `sha256sum` against a pinned `GO_LIBRESPOT_SHA256` (the implementer downloads the asset once and pins the real hash), extract, `sudo install -m 755 go-librespot /usr/local/bin/go-librespot`. Skip download when `/usr/local/bin/go-librespot` exists and a marker file `/usr/local/share/nts-pi-player/go-librespot.version` contains `v0.10.7`.
  - Only on arm64 (`uname -m` = `aarch64`); otherwise print a red warning and skip.
  - Config dir `/var/lib/nts-pi-player/go-librespot` (`sudo install -d -o ${USER_NAME} -g ${USER_NAME}`); render `config.yml` there every run (card rule same as AirPlay: `DAC_CARD`, else `Headphones`, else `default`; device `plughw:CARD=<card>,DEV=0`).
  - `/etc/systemd/system/go-librespot.service`: `User=${USER_NAME}`, `SupplementaryGroups=audio`, `ExecStart=/usr/local/bin/go-librespot --config_dir /var/lib/nts-pi-player/go-librespot`, `Restart=on-failure`, `RestartSec=5`, `After=network-online.target sound.target avahi-daemon.service`, `Wants=network-online.target avahi-daemon.service`, `WantedBy=multi-user.target`. `daemon-reload`, `enable`, `restart go-librespot`, then `restart nts-pi-player`.
- README "Spotify": Pi appears in Spotify's device list for anyone on the Wi-Fi with Premium; takes over like AirPlay; Android Spotify app currently can't log in (go-librespot issue #458), iPhone/desktop fine; `NTS_SPEAKER_NAME`, `NTS_SPOTIFY=0`; volume is per-session from the phone, under the DAC ceiling, and go-librespot remembers it; status/logs `systemctl status go-librespot`, `journalctl -u go-librespot`; turn off `sudo systemctl disable --now go-librespot`.

- [ ] **Step 1:** Write template + setup step + README.
- [ ] **Step 2:** Verify: `bash -n scripts/setup.sh`; extract and run the name/volume validation + both template renders into the scratchpad with defaults, `%H`, and a name containing `&`/`|` (same harness style as the AirPlay work); check no `@...@` placeholders remain; `python3 -c "import yaml"` is not available — instead eyeball the rendered YAML.
- [ ] **Step 3:** Confirm the pinned SHA-256 matches a fresh download (`curl -L ... | shasum -a 256`).
