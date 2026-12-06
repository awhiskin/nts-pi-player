# AirPlay Receiver Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Pi an AirPlay 2 speaker (shairport-sync, direct to the DAC) that takes over from NTS, locks the UI while receiving, shows the sender and track info, and hands back to an idle NTS.

**Architecture:** shairport-sync session hooks `curl` two loopback-only endpoints on the backend; the begin hook blocks until mpv has released the DAC. A new `backend/receiver.py` holds the pure pieces (DAC status from `/proc/asound`, metadata FIFO parser/reader, D-Bus session drop, receiver state); `app.py` wires them in. Both UIs draw a full-screen overlay from a new `receiver` WebSocket message.

**Tech Stack:** Python 3 asyncio / FastAPI / stdlib unittest; QML (Qt 6); vanilla JS/CSS; bash (setup.sh); shairport-sync 5.6.3 + nqptp 1.2.9 built from source.

**Spec:** `docs/superpowers/specs/2026-12-06-airplay-receiver-design.md`

## Global Constraints

- Audio stays ALSA direct-to-DAC; no PipeWire, no dmix.
- Pin shairport-sync tag `5.6.3`, nqptp tag `1.2.9`.
- Hook endpoints: `POST /receiver/airplay/begin`, `POST /receiver/airplay/end`; loopback clients only (`127.0.0.1`, `::1`, plus `testclient` for FastAPI's TestClient), else 403.
- `active_state_timeout = 30.0`; pause backstop `30` s; DAC-free wait cap `2` s, poll `0.05` s; DropSession timeout `3` s; hook curl `-m 5`.
- Metadata FIFO: `/tmp/shairport-sync-metadata`.
- WS message: `{"type":"receiver","source":null|"airplay","client":str,"title":str,"artist":str,"album":str,"artwork":null|"/receiver/artwork?v=<n>"}`.
- After AirPlay ends NTS is idle; nothing auto-plays.
- Tests: `.venv/bin/python -m unittest` (stdlib unittest, `mock`), all must pass.
- Commits: the user's standing rule is no `git commit` without an explicit ask — skip the commit steps; leave changes in the working tree on branch `airplay-receiver`.

## Review Focus

1. Begin arriving while `_handle_play` is mid-resolve → play is abandoned, mpv never loads (test in Task 5).
2. Backend restarted while an AirPlay session holds the DAC → NTS play drops the session (decided from `/proc`, no flag) (test in Task 5).
3. Phone resumes after the 30 s pause backstop ended AirPlay → overlay + lock come back via `prsm` (test in Task 5).
4. Metadata items split across FIFO reads, and items with no `<data>` → parsed correctly (test in Task 2).
5. Not a Pi (no `/proc/asound`, no FIFO, no busctl) → everything no-ops and NTS behaves as before (tests in Tasks 1, 3, 4).

---

### Task 1: DAC status helpers + `Player.pid`

**Files:**
- Create: `backend/receiver.py`
- Modify: `backend/player.py` (add `pid` property on `Player`)
- Test: `tests/test_receiver.py`

**Interfaces:**
- Produces:
  - `dac_card(device: Optional[str]) -> Optional[str]` — `"alsa/plughw:CARD=Pro,DEV=0"` → `"Pro"`; `None`/no `CARD=` → `None`.
  - `dac_status(card: Optional[str], proc_root: Path = Path("/proc/asound")) -> tuple[str, Optional[int]]` — reads `<proc_root>/<card>/pcm0p/sub0/status`; `("free", None)` if text starts with `closed`; `("busy", pid)` parsing `owner_pid : N` (pid `None` if absent); `("unknown", None)` if card is None or file missing.
  - `async wait_dac_free(card: Optional[str], timeout: float = 2.0, interval: float = 0.05, proc_root: Path = ...) -> bool` — True when free or unknown; False on timeout (logs a warning).
  - `Player.pid -> Optional[int]` — mpv's pid if running.

- [ ] **Step 1: Write failing tests** in `tests/test_receiver.py`, class `DacStatusTests`, using a temp dir as `proc_root`:
  - `test_dac_card_parses_card_id`: `dac_card("alsa/plughw:CARD=Pro,DEV=0") == "Pro"`; `dac_card(None) is None`; `dac_card("auto") is None`.
  - `test_status_free`: file text `"closed\n"` → `("free", None)`.
  - `test_status_busy_with_owner`: text `"state: RUNNING\nowner_pid   : 1234\n"` → `("busy", 1234)`.
  - `test_status_unknown_without_file_or_card`: missing file → `("unknown", None)`; card None → `("unknown", None)`.
  - `test_wait_free_returns_when_released`: busy file rewritten to `closed` after 0.1 s by a task → `True`.
  - `test_wait_free_times_out`: stays busy, `timeout=0.1` → `False`.
- [ ] **Step 2:** Run `.venv/bin/python -m unittest tests.test_receiver -v` → FAIL (ImportError).
- [ ] **Step 3:** Implement the three functions in `backend/receiver.py` and `Player.pid` (`self._proc.pid if self._proc and self._proc.poll() is None else None`).
- [ ] **Step 4:** Run the tests → PASS.

### Task 2: Metadata parser + receiver state

**Files:**
- Modify: `backend/receiver.py`
- Test: `tests/test_receiver.py`

**Interfaces:**
- Produces:
  - `class MetadataParser` with `feed(data: bytes) -> list[tuple[str, str, bytes]]` — buffers, returns complete items as `(type, code, payload)`, type/code decoded from 8 hex chars to 4-char ASCII (`"636f7265"` → `"core"`), payload base64-decoded (`b""` when no `<data>`). Ignores garbage between items; caps buffer at 8 MiB (drop buffer + log if exceeded).
  - `class ReceiverState` with attrs `source: Optional[str]`, `client: str`, `title: str`, `artist: str`, `album: str`, `art: Optional[bytes]`, `art_type: str`, `art_version: int`; methods:
    - `message() -> dict` — the WS payload (Global Constraints); `artwork` is `f"/receiver/artwork?v={art_version}"` when `art` is set, else None.
    - `clear_track() -> None` — empties title/artist/album/art.
    - `handle_item(type: str, code: str, data: bytes) -> Optional[str]` — applies the item and returns an event: `"resume"` for `ssnc/pbeg` and `ssnc/prsm`; `"pause"` for `ssnc/paus`; `"changed"` for `ssnc/snam` (new name; if it differs from a non-empty current client, `clear_track()` first), `ssnc/mden`, `ssnc/pcen`, and for `core/minm|asar|asal` and `ssnc/PICT` *only when outside a `mdst…mden` bundle*; else None. `PICT` with empty data sets `art=None`; otherwise sets `art`, `art_type` (`image/png` if bytes start with `\x89PNG`, else `image/jpeg`) and bumps `art_version`. Text payloads decode as UTF-8 with `errors="replace"`.

- [ ] **Step 1: Write failing tests** (`MetadataParserTests`, `ReceiverStateTests`), building items with a helper `item(t, c, payload=b"")` that produces the exact pipe format from the spec:
  - `test_parses_item_with_data`: `feed(item("core","minm",b"Song"))` → `[("core","minm",b"Song")]`.
  - `test_parses_item_without_data`: `item("ssnc","pbeg")` → `[("ssnc","pbeg",b"")]`.
  - `test_item_split_across_feeds`: feed first 30 bytes → `[]`; feed rest → one item.
  - `test_two_items_one_feed`.
  - `test_picture_bytes_round_trip`: 3 KB of bytes starting `\xff\xd8`.
  - `test_message_idle`: new state → `{"type":"receiver","source":None,"client":"","title":"","artist":"","album":"","artwork":None}`.
  - `test_bundle_reports_changed_once`: `mdst`, `minm`, `asar`, `asal` return None; `mden` returns `"changed"`; fields set.
  - `test_snam_new_client_clears_track`: client "A" with title set, `snam` "B" → title "" and client "B".
  - `test_pict_sets_art_and_version`: jpeg bytes → `art_type=="image/jpeg"`, `message()["artwork"]=="/receiver/artwork?v=1"`; empty PICT → artwork None.
  - `test_pause_resume_events`: `paus`→`"pause"`, `prsm`→`"resume"`, `pbeg`→`"resume"`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement. Parse with a regex over the buffer: `rb"<item><type>([0-9a-f]{8})</type><code>([0-9a-f]{8})</code><length>(\d+)</length>(?:\s*<data encoding=\"base64\">\s*(.*?)</data>)?\s*</item>"` with `re.S`; keep the unparsed tail.
- [ ] **Step 4:** Run → PASS.

### Task 3: Metadata FIFO reader

**Files:**
- Modify: `backend/receiver.py`
- Test: `tests/test_receiver.py`

**Interfaces:**
- Produces: `class MetadataReader(path: str, on_item: Callable[[str, str, bytes], Awaitable[None]], retry: float = 3.0)` with `start() -> None` (spawns a task) and `async stop() -> None`.
  - Loop: if the FIFO doesn't exist, sleep `retry` and try again. Open `os.open(path, os.O_RDONLY | os.O_NONBLOCK)`, register `loop.add_reader`; on readable, `os.read(fd, 65536)`: bytes → feed a fresh `MetadataParser` and `await on_item(...)` for each item (exceptions from `on_item` logged, not raised); `b""` (writer closed) or `OSError` → remove reader, close fd, sleep `retry`, reopen. Never raises out of the task.

- [ ] **Step 1: Write failing tests** (`MetadataReaderTests`, `IsolatedAsyncioTestCase`):
  - `test_reads_items_from_fifo`: `os.mkfifo` in a temp dir; start reader with `retry=0.05`; open the FIFO for writing (non-blocking, retrying until the reader has it open), write two items; assert `on_item` received both within 1 s.
  - `test_missing_fifo_is_quiet`: path doesn't exist; start, sleep 0.15, stop → no exception, `on_item` never called.
  - `test_reopens_after_writer_closes`: write item, close writer, reopen writer, write another → both received.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run → PASS.

### Task 4: Drop the AirPlay session over D-Bus

**Files:**
- Modify: `backend/receiver.py`
- Test: `tests/test_receiver.py`

**Interfaces:**
- Produces: `async drop_airplay_session(timeout: float = 3.0) -> bool` — runs `busctl call org.gnome.ShairportSync /org/gnome/ShairportSync org.gnome.ShairportSync DropSession` via `asyncio.create_subprocess_exec` (stdout/stderr captured); True on exit 0; False (logged) on `FileNotFoundError`, non-zero exit, or timeout (kill the process).

- [ ] **Step 1: Write failing tests** (`DropSessionTests`), patching `asyncio.create_subprocess_exec`:
  - `test_drop_calls_busctl`: asserts the exact argv above; returns True on returncode 0.
  - `test_drop_false_when_busctl_missing`: side_effect `FileNotFoundError` → False.
  - `test_drop_false_on_nonzero_exit`.
  - `test_drop_times_out`: `communicate` sleeps 1 s, `timeout=0.05` → False and `kill()` called.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.

### Task 5: Wire the receiver into the backend

**Files:**
- Modify: `backend/app.py`
- Test: `tests/test_app_receiver.py` (new)

**Interfaces:**
- Consumes: everything from Tasks 1–4; `pick_audio_device()` from `backend/player.py`.
- Produces (module-level in `app.py`):
  - `receiver_state = ReceiverState()`; `AUDIO_CARD = dac_card(pick_audio_device())` computed in `lifespan` (module default None).
  - `async push_receiver() -> None` — broadcasts `receiver_state.message()`.
  - `async receiver_begin() -> None` — idempotent. If `source` already `"airplay"`: return. Else: cancel pause backstop; `await player.stop()`; `_reset_now_playing()`; `await push_now_playing()`; `source="airplay"`; `dimmer.on_activity()`; `await push_receiver()`; `await wait_dac_free(AUDIO_CARD)`.
  - `async receiver_end() -> None` — idempotent; cancel backstop; `source=None`; `clear_track()`; `client=""`; `await push_receiver()`.
  - `async on_metadata_item(type, code, data)` — `ev = receiver_state.handle_item(...)`; `"resume"` → cancel backstop, and `await receiver_begin()` if source is None; `"pause"` → arm backstop task (`RECEIVER_PAUSE_END_SECONDS = 30.0`, then `receiver_end()`); `"changed"` → `push_receiver()` only if source is set.
  - Routes: `POST /receiver/airplay/begin` → `receiver_begin()`, `{"ok": true}`; `POST /receiver/airplay/end` → `receiver_end()`; both 403 unless `request.client.host in {"127.0.0.1", "::1", "testclient"}`. `GET /receiver/artwork` → 404 if no art, else `Response(art, media_type=art_type, headers={"Cache-Control": "no-store"})`.
  - `on_encoder_event`: if `receiver_state.source`: `dimmer.on_activity()` and return without broadcasting.
  - `handle_message`: if `receiver_state.source` and type in `{"play","pause","resume","stop","set_volume"}` → return.
  - `websocket_endpoint`: send `receiver_state.message()` right after the initial `now_playing`.
  - `_handle_play`: after resolving the URL (and the `url is None` branch): `status, owner = dac_status(AUDIO_CARD)`; if `status == "busy" and owner != player.pid`: `await drop_airplay_session()` then `await wait_dac_free(AUDIO_CARD)`. Then, immediately before `player.play(url)`: if `receiver_state.source` → return (leave now_playing as begin left it).
  - `lifespan`: compute `AUDIO_CARD`; start `MetadataReader("/tmp/shairport-sync-metadata", on_metadata_item)`; stop it on shutdown.

- [ ] **Step 1: Write failing tests** in `tests/test_app_receiver.py` (patch `app.player` with an `AsyncMock`-based fake exposing `stop`, `play`, `pid`; patch `app.broadcast`, `app.dimmer`, `app.resolve_play_url`, `receiver.drop_airplay_session` as used by app, `app.dac_status`, `app.wait_dac_free`; fresh `ReceiverState` per test):
  - `test_begin_stops_nts_and_locks`: now_playing playing channel-1 → after `receiver_begin()`: `player.stop` awaited, `now_playing["state"]=="idle"`, broadcasts include `{"type":"receiver","source":"airplay",...}`, `wait_dac_free` awaited.
  - `test_begin_is_idempotent`: second call → `player.stop` awaited once in total.
  - `test_end_returns_to_idle_nts`: after begin then end → source None, last receiver broadcast has source None, `player.play` never called.
  - `test_encoder_ignored_while_receiving`: `on_encoder_event({"event":"click"})` → no `encoder` broadcast, `dimmer.on_activity` called.
  - `test_play_message_ignored_while_receiving`: `handle_message(ws, {"type":"play","card_id":"channel-1"})` → no play task / `player.play` not called.
  - `test_begin_during_resolve_abandons_play` (Review Focus 1): `resolve_play_url` blocks on an Event; start `_handle_play("channel-1")`, run `receiver_begin()`, release → `player.play` not called.
  - `test_play_drops_foreign_session` (Review Focus 2): `dac_status` → `("busy", 999)`, `player.pid` 123 → `drop_airplay_session` awaited before `player.play`.
  - `test_play_does_not_drop_when_mpv_owns_dac`: `("busy", 123)` with pid 123 → no drop. Also `("unknown", None)` → no drop.
  - `test_prsm_after_backstop_relocks` (Review Focus 3): begin, `paus`, backstop fires (patch `RECEIVER_PAUSE_END_SECONDS` to 0.01) → source None; then `prsm` → source "airplay".
  - `test_metadata_before_begin_not_broadcast`: `minm` outside bundle while idle → no receiver broadcast; after begin the message carries the title.
  - `test_hook_endpoints_loopback_only`: TestClient POST begin → 200 (testclient host); patch the check to see a LAN host `192.168.1.5` → 403.
  - `test_artwork_endpoint`: 404 with no art; after a PICT item → 200 with `image/jpeg` body.
  - `test_new_client_gets_receiver_message`: TestClient websocket connect → second message is `type == "receiver"`.
- [ ] **Step 2:** Run `.venv/bin/python -m unittest tests.test_app_receiver -v` → FAIL.
- [ ] **Step 3:** Implement as specified.
- [ ] **Step 4:** Run the whole suite `.venv/bin/python -m unittest` → PASS (43 existing + new).

### Task 6: Qt overlay

**Files:**
- Create: `qtui/qml/ReceiverOverlay.qml`
- Modify: `qtui/qml/Store.qml` (add `property var receiver: ({ source: null, client: "", title: "", artist: "", album: "", artwork: null })`), `qtui/qml/Main.qml`, `qtui/qml/qmldir` or resource list if files are registered there (check how `ArtImage.qml` is picked up and follow it).

**Interfaces:**
- Consumes: the `receiver` WS message.
- Produces: `ReceiverOverlay { backendBase: string }` — full-stage item, `visible`/opacity driven by `Store.receiver.source !== null`, fades 320 ms with `Theme.easeOut`. Contents: phase 1 — eyebrow `"AIRPLAY"` and client name (uppercase, `MetaLabel`/`Eyebrow` styling); phase 2 — when `artwork` is set, full-bleed `ArtImage` (or `Image`) from `backendBase + artwork`, dark scrim, then `AIRPLAY · CLIENT`, title (uppercase, large like NowPlayingPage), `ARTIST — ALBUM`. A `MouseArea { anchors.fill: parent; acceptedButtons: Qt.AllButtons }` swallows pointer input. `z` above chrome (chrome is `z: 10`, volume peek `11` → use `20`).

- [ ] **Step 1:** In `Main.qml` `onTextMessageReceived`: `else if (msg.type === "receiver") { const was = Store.receiver.source; Store.receiver = msg; if (was && !msg.source) win.goToTopLevel() }`. Derive `backendBase` from `backendUrl` (`ws://host:port/ws` → `http://host:port`).
- [ ] **Step 2:** Create `ReceiverOverlay.qml` and instantiate it inside `stage` after the volume peek.
- [ ] **Step 3:** Verify: `qmllint` if available (`/opt/homebrew/bin/qmllint` or `pyside6-qmllint`) on the changed files; otherwise run the UI locally if PySide6 is installed (`python qtui/main.py` per README) against the dev backend and `curl -X POST localhost:8000/receiver/airplay/begin` / `end`. Record which verification was possible.

### Task 7: Browser overlay

**Files:**
- Modify: `frontend/carousel.js`, `frontend/style.css`, `frontend/index.html` (bump `?v=` on both assets).

**Interfaces:**
- Consumes: the `receiver` WS message.
- Produces: `<div id="receiver-overlay">` inside `#stage`, hidden unless `source`; same content as Task 6 (eyebrow, client; art background + scrim + title/artist/album when present). Shown with a `.on` class and a 320 ms opacity transition; `pointer-events: auto` when on (swallows clicks). On `source` going null: `goToTopLevel()`.

- [ ] **Step 1:** Add the element, CSS (reuse existing `meta-label` and NP title classes where they fit), and a `renderReceiver(msg)` handler in the WS `message` listener. Escape text via `textContent`.
- [ ] **Step 2:** Verify with `node --check frontend/carousel.js`, then run the backend locally (`.venv/bin/uvicorn backend.app:app --port 8000`), open the page, and toggle begin/end with curl; check the overlay appears and disappears and that keys do nothing while it's up. Record what was verified.

### Task 8: Install + docs

**Files:**
- Create: `scripts/shairport-sync.conf.in`
- Modify: `scripts/setup.sh` (new step between the DAC step and the smoke test), `README.md` (AirPlay section).

**Interfaces:**
- Template placeholders: `@OUTPUT_DEVICE@`, `@BACKEND@` (`http://127.0.0.1:8000`). Content per spec: `general.name = "%H"`; `alsa.output_device = "@OUTPUT_DEVICE@"`, `disable_standby_mode = "never"`, no `mixer_control_name`; `sessioncontrol` with `run_this_before_play_begins = "/usr/bin/curl -fsS -m 5 -X POST @BACKEND@/receiver/airplay/begin"`, `run_this_after_exiting_active_state = "/usr/bin/curl -fsS -m 5 -X POST @BACKEND@/receiver/airplay/end"`, `wait_for_completion = "yes"`, `active_state_timeout = 30.0`; `metadata` enabled, cover art on, `pipe_name = "/tmp/shairport-sync-metadata"`.
- setup.sh step: skipped when `NTS_AIRPLAY=0`. apt build deps from the spec + `curl`. Clone/fetch into `~/.cache/nts-pi-player/src/{nqptp,shairport-sync}` at the pinned tags; build+install each only when the installed version doesn't match (`nqptp -V`, `shairport-sync -V` containing `5.6.3` and `AirPlay2`). Card: reuse the DAC step's `DAC_CARD` if set, else `Headphones`; `OUTPUT_DEVICE="plughw:CARD=${CARD},DEV=0"`. Render the template with `sed` to `/etc/shairport-sync.conf` via `sudo tee`. `systemctl enable nqptp shairport-sync`; restart nqptp then shairport-sync.
- README: what AirPlay does (takes over, NTS idle after, screen locked), device name = hostname, build takes a few minutes, `NTS_AIRPLAY=0` opt-out, status/log commands, `NTS_AUDIO_DEVICE` override means editing `/etc/shairport-sync.conf` to match, UDP 319/320 if firewalled.

- [ ] **Step 1:** Write the template and setup step.
- [ ] **Step 2:** Verify: `bash -n scripts/setup.sh`; `shellcheck scripts/setup.sh` if installed; render the template locally with the same `sed` into the scratchpad and eyeball it.
- [ ] **Step 3:** README section.
