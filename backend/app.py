import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from backend import nts, recent, recent_decks, resolver, state
from backend.backlight import BacklightDimmer
from backend.encoder import EncoderEvent, make_encoder
from backend.player import Player, pick_audio_device
from backend.receiver import (
    MetadataReader,
    ReceiverState,
    dac_card,
    dac_owner_name,
    drop_airplay_session,
    wait_dac_free,
)
from backend.spotify import SpotifyClient, fetch_bytes

LIVE_STREAMS = {
    "channel-1": "https://stream-relay-geo.ntslive.net/stream",
    "channel-2": "https://stream-relay-geo.ntslive.net/stream2",
}

# Top-level decks backed by NTS collections endpoints. Keyed by the
# frontend deck_id; the value is the API slug + whether to paginate.
# Picks is a curated 12-item set with no metadata.count — pagination
# would dilute the curation, so we stop after one page. Latest reports
# total via metadata.resultset.count and we walk it page-by-page.
COLLECTION_DECKS = {
    "nts-picks": {"slug": "nts-picks",       "paginate": False, "max_items": None},
    # LATEST has tens of thousands of items in the API — capping at 120
    # (~10 server-pages) keeps the deck navigable. Past that the user
    # should reach for a more specific filter (mood/genre).
    "latest":    {"slug": "recently-added",  "paginate": True,  "max_items": 120},
}

PAGE_SIZE = 30
DEFAULT_VOLUME = 60
SCHEDULE_REFRESH_INTERVAL = 15 * 60.0  # idle re-fetch cadence (s)
SCHEDULE_RETRY_INTERVAL = 60.0          # re-fetch sooner after a failure
EPISODE_BOUNDARY_SLACK = 0.5            # wake just past start_timestamp so the new ep is current
# A stream left paused this long gets stopped automatically. Replaces the
# old manual stop gesture (click in scroll mode) — see
# docs/superpowers/specs/2026-05-13-control-paradigm-flip-design.md.
PAUSE_AUTO_STOP_SECONDS = 15 * 60.0

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

# AirPlay (shairport-sync) — see docs/superpowers/specs/2026-12-06-airplay-receiver-design.md.
# Metadata FIFO, created by a tmpfiles.d rule from setup.sh. /run rather
# than /tmp so a PrivateTmp= on either service can't hide it.
AIRPLAY_METADATA_PIPE = "/run/nts-pi-player/airplay-metadata"
# A phone left paused this long hands the Pi back to NTS, even if
# shairport-sync's own active-state timeout hasn't fired.
RECEIVER_PAUSE_END_SECONDS = 10.0
# Only shairport-sync's hooks (curl on the Pi itself) may call the
# begin/end endpoints. "testclient" is FastAPI's TestClient.
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "testclient"}


def _spotify_start_volume(value: Optional[str]) -> int:
    """NTS_SPOTIFY_VOLUME as a 0–100 percentage; 25 when unset or bad."""
    try:
        return max(0, min(100, int(value if value is not None else "25")))
    except ValueError:
        return 25


# Spotify (Soloist) — see docs/superpowers/specs/2026-12-06-spotify-soloist-design.md.
# The phone sets its own remembered volume when a session starts, just
# before or just after playback begins. Each session starts muted; any
# volume the phone sends until SPOTIFY_SETTLE_SECONDS after the first
# `playing` is set back to this, then the output is unmuted.
SPOTIFY_START_VOLUME = _spotify_start_volume(os.getenv("NTS_SPOTIFY_VOLUME"))
SPOTIFY_SETTLE_SECONDS = 1.0
# The knob steps Spotify's volume by this much. Volume reports from Soloist
# are ignored for SPOTIFY_KNOB_QUIET_SECONDS after a turn: they're echoes
# of earlier steps and would pull the count back.
SPOTIFY_KNOB_STEP = 5
SPOTIFY_KNOB_QUIET_SECONDS = 1.0
# Soloist's private PipeWire (see scripts/setup.sh): where wpctl finds it.
SOLOIST_RUNTIME_DIR = os.getenv("NTS_SOLOIST_RUNTIME_DIR", "/run/nts-soloist")

# RECENT LISTENS layout: "none" (one newest-first list, default) or
# "genre" (genre → subgenre → episodes). Read once at startup.
RECENT_GROUPING = recent_decks.grouping_from_env(os.getenv("NTS_RECENT_GROUPING"))

log = logging.getLogger(__name__)

# uvicorn configures only its own loggers, so the backend's INFO lines
# (why playback started and stopped) would otherwise be dropped. They go
# to stderr, which systemd puts in the journal.
_backend_log = logging.getLogger("backend")
if not _backend_log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    _backend_log.addHandler(_handler)
    _backend_log.setLevel(logging.INFO)


def _playing_desc() -> str:
    """What NTS is doing, for the log: e.g. "channel-1 (playing, 1234s in)"."""
    card = now_playing.get("card_id") or "nothing"
    state = now_playing.get("state")
    elapsed = now_playing.get("elapsed")
    if isinstance(elapsed, (int, float)):
        return f"{card} ({state}, {elapsed:.0f}s in)"
    return f"{card} ({state})"

connections: set[WebSocket] = set()
player = Player()
encoder = make_encoder()


async def on_screen_dimmed() -> None:
    await broadcast({"type": "screen_dimmed"})


dimmer = BacklightDimmer(on_idle=on_screen_dimmed)

# article path -> soundcloud url, populated as episode decks are built
_episode_audio: dict[str, str] = {}

# article path -> {"location", "genre_ids"}, captured as episode decks are
# built so a play can be recorded in Recent Listens without another fetch.
_episode_info: dict[str, dict] = {}

# card_id -> {"title", "subtitle", "artwork"} for now_playing display.
_card_meta: dict[str, dict] = {}

# What's currently loaded in the player (drives live-aware pause/resume).
_current_card_id: Optional[str] = None

# Auto-advance queue: ordered list of playable card_ids in the deck the user
# initiated playback from, plus the index of the currently-playing item.
# The frontend supplies the list on each user-initiated play; the backend
# walks forward through it on each `end-file` (eof) event.
_queue: list[str] = []
_queue_index: int = -1

# In-memory live-channel schedule, derived from the NTS live API's now/next*
# blocks. Keys are card ids ("channel-1", "channel-2"); values are episodes
# sorted by start time. The schedule loop walks this against the server clock
# to flip episodes precisely at start_timestamp, independent of how quickly
# NTS updates their `now` field upstream.
_schedule: dict[str, list[dict]] = {}
_schedule_attempted_at: float = 0.0  # monotonic ts of last refresh attempt
_schedule_succeeded_at: float = 0.0  # monotonic ts of last successful refresh
_schedule_kick = asyncio.Event()      # set by triggers (play/pause)

# Pause-auto-stop task. Armed when the stream transitions to paused;
# cancelled on resume, on a fresh play, on eof, or on explicit stop. If
# it runs to completion, the player is stopped and now_playing goes idle.
_pause_auto_stop_task: Optional[asyncio.Task] = None

# Who's in charge of the DAC: None = NTS, else "airplay" (shairport-sync)
# or "spotify" (Spotify Soloist).
receiver_state = ReceiverState()
# The DAC's ALSA card id (e.g. "Pro"), set at startup. None = can't tell
# (dev machine), which turns the DAC-busy checks into no-ops.
AUDIO_CARD: Optional[str] = None
_receiver_pause_end_task: Optional[asyncio.Task] = None
_receiver_begin_task: Optional[asyncio.Task] = None
# The program each receiver source plays through, as the DAC's owner
# shows up in /proc (see dac_owner_name). Soloist plays through its own
# PipeWire instance, which is what opens the DAC.
RECEIVER_OWNER = {"airplay": "shairport-sync", "spotify": "pipewire"}

now_playing: dict = {
    "state": "idle",
    "title": "",
    "subtitle": "",
    "time_range": "",
    "location": "",
    "artwork": None,
    "elapsed": None,
    "duration": None,
    "paused": False,
    "is_live": False,
    "card_kind": "",
    "card_id": None,
    "volume": DEFAULT_VOLUME,
}


def _is_live_card(card_id: Optional[str]) -> bool:
    """Live channels and Infinite Mixtapes are continuous streams: no
    meaningful duration, and pause/resume should re-join the live edge
    rather than play buffered audio."""
    if not card_id:
        return False
    return card_id in LIVE_STREAMS or card_id.startswith("mixtape:")


def _card_kind(card_id: Optional[str]) -> str:
    """One of "live" / "mixtape" / "episode" / "" — drives UI eyebrow
    styling on the Now Playing card."""
    if not card_id:
        return ""
    if card_id in LIVE_STREAMS:
        return "live"
    if card_id.startswith("mixtape:"):
        return "mixtape"
    if card_id.startswith("episode:"):
        return "episode"
    return ""


async def broadcast(message: dict) -> None:
    payload = json.dumps(message)
    dead: list[WebSocket] = []
    for ws in connections:
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        connections.discard(ws)


async def push_now_playing() -> None:
    # Mirror loading state into the dimmer so the screen doesn't fade while
    # an episode is resolving/buffering. set_loading is idempotent on
    # no-change, so calling it on every broadcast is cheap.
    dimmer.set_loading(now_playing["state"] == "loading")
    await broadcast({"type": "now_playing", **now_playing})


def _is_local(ws: WebSocket) -> bool:
    client = getattr(ws, "client", None)
    return client is not None and client.host in ("127.0.0.1", "::1", "localhost")


async def broadcast_encoder(event: dict, origin: Optional[WebSocket]) -> None:
    """Send an encoder event to every UI, telling exactly one of them to
    act on it. Each UI keeps its own cursor and mirrors every event, so
    each would otherwise send its own play for whatever it has focused,
    and when two cursors disagree the last play to resolve wins.

    The acting UI is the one the input came from (`origin`): the browser
    whose keyboard was used, or for the physical knob (origin None) the
    Pi's own screen, which connects over loopback. With no local UI
    connected, every UI acts on the knob, as before."""
    targets = list(connections)
    if origin is None:
        local = [ws for ws in targets if _is_local(ws)]
        acting = set(local) if local else set(targets)
    else:
        acting = {origin}
    dead: list[WebSocket] = []
    for ws in targets:
        try:
            await ws.send_text(json.dumps({"type": "encoder", **event, "act": ws in acting}))
        except Exception:
            dead.append(ws)
    for ws in dead:
        connections.discard(ws)


async def on_encoder_event(event: EncoderEvent, origin: Optional[WebSocket] = None) -> None:
    # Any encoder source — GPIO, browser keyboard, LAN client — counts as
    # activity. Keeping the dim gate tied to physical-only meant the UI
    # would advance under remote input while the screen stayed dark.
    dimmer.on_activity()
    if receiver_state.source == "spotify":
        # Spotify: turn = volume, press = pause/play. Nothing reaches the
        # UIs, so nothing navigates underneath the overlay.
        await _spotify_knob(event)
        return
    if receiver_state.source:
        # Receiving AirPlay: the Pi is just a speaker. Input wakes the
        # screen but doesn't reach the UIs.
        return
    await broadcast_encoder(dict(event), origin)


# ── Receivers (AirPlay, Spotify) ────────────────────────────────────

async def push_receiver() -> None:
    await broadcast(receiver_state.message())


async def receiver_begin(source: str) -> None:
    """A receiver ("airplay" or "spotify") is starting: stop NTS and any
    other receiver, and hand it the DAC. Last started wins. Returns once
    the DAC is actually free (capped), because shairport-sync's begin
    hook waits for this before opening it.

    Idempotent for the source already in charge — a call that lands while
    that source's hand-over is still running (the metadata pipe's `pbeg`
    and the hook race each other) waits for it. A different source
    doesn't wait for an older hand-over; it does its own."""
    global _receiver_begin_task
    _cancel_receiver_pause_end()
    if receiver_state.source != source:
        previous = receiver_state.source
        receiver_state.generation += 1
        receiver_state.source = source
        _receiver_begin_task = asyncio.create_task(
            _hand_over_to_receiver(source, receiver_state.generation, previous)
        )
    task = _receiver_begin_task
    if task is not None and not task.done():
        await asyncio.shield(task)


def _receiver_current(source: str, generation: int) -> bool:
    """Is this hand-over still the one in charge?"""
    return receiver_state.source == source and receiver_state.generation == generation


async def _hand_over_to_receiver(
    source: str, generation: int, previous: Optional[str] = None
) -> None:
    if now_playing.get("state") != "idle":
        log.warning("%s took over: stopping NTS %s", source, _playing_desc())
    else:
        log.info("%s took over (previous receiver: %s)", source, previous)
    await player.stop()
    _reset_now_playing()
    await push_now_playing()
    # Every step that stops another receiver re-checks that this
    # hand-over is still current, so a stale one can't stop the source
    # that has since taken over.
    if (
        source != "airplay"
        and _receiver_current(source, generation)
        and (previous == "airplay" or dac_owner_name(AUDIO_CARD) == "shairport-sync")
    ):
        await drop_airplay_session()
        # Its end hook will be ignored (AirPlay isn't in charge), so
        # forget its track here.
        receiver_state.clear("airplay")
    if (
        source != "spotify"
        and _receiver_current(source, generation)
        and spotify.active
    ):
        # Even a paused session: it would otherwise fail to resume later
        # while someone else has the DAC.
        await _end_spotify_session()
    if not _receiver_current(source, generation):
        return
    dimmer.on_activity()
    await push_receiver()
    # The source itself may already hold the DAC (a resume after the pause
    # backstop) — don't wait for it to let go.
    await wait_dac_free(AUDIO_CARD, allow=frozenset({RECEIVER_OWNER[source]}))


async def receiver_end(source: str) -> None:
    """A receiver's session is over: back to NTS, idle. Ignored unless
    that source is the one in charge (an AirPlay end hook arriving after
    Spotify took over mustn't hand the Pi back to NTS)."""
    if receiver_state.source != source:
        return
    _cancel_receiver_pause_end()
    log.info("%s session ended: back to NTS, idle", source)
    receiver_state.source = None
    if source != "spotify":
        # A Spotify session outlives the pause backstop (a resume may not
        # resend the track), so its track stays; going inactive and
        # _end_spotify_session() clear it.
        receiver_state.clear(source)
    await push_receiver()


def _arm_receiver_pause_end(source: str) -> None:
    """Start (or restart) the pause backstop for `source`."""
    global _receiver_pause_end_task
    _cancel_receiver_pause_end()
    _receiver_pause_end_task = asyncio.create_task(_receiver_pause_end_runner(source))


def _cancel_receiver_pause_end() -> None:
    global _receiver_pause_end_task
    task = _receiver_pause_end_task
    _receiver_pause_end_task = None
    if task is not None and not task.done() and task is not asyncio.current_task():
        task.cancel()


async def _receiver_pause_end_runner(source: str) -> None:
    try:
        await asyncio.sleep(RECEIVER_PAUSE_END_SECONDS)
    except asyncio.CancelledError:
        return
    await receiver_end(source)


async def on_metadata_item(type_: str, code: str, data: bytes) -> None:
    event = receiver_state.handle_item(type_, code, data)
    if event == "resume":
        if receiver_state.source is None:
            # The phone resumed after the pause backstop handed the Pi
            # back to NTS. No begin hook fires for that, so begin here.
            await receiver_begin("airplay")
        elif receiver_state.source == "airplay":
            _cancel_receiver_pause_end()
    elif event == "pause":
        if receiver_state.source == "airplay":
            _arm_receiver_pause_end("airplay")
    elif event == "changed" and receiver_state.source == "airplay":
        await push_receiver()


# ── Spotify (Soloist) ───────────────────────────────────────────────

# Soloist's last is_active as this app has seen it: None until the first
# one after a (re)connect, which is the snapshot Soloist sends every new
# client. Kept here rather than read from spotify.active, which the client
# updates before handing us the event, so we can tell a session starting.
_spotify_was_active: Optional[bool] = None
# A session started and its volume hasn't settled yet: the output is muted
# and any volume the phone sends is set back to _spotify_target_volume.
_spotify_volume_reset_pending = False
# The level a settling session is held at: SPOTIFY_START_VOLUME, moved by
# the knob if someone turns it meanwhile.
_spotify_target_volume = 25
# Ends the settling SPOTIFY_SETTLE_SECONDS after the first `playing`.
_spotify_settle_task: Optional[asyncio.Task] = None
# When the knob last changed Spotify's volume (loop time), or None.
_spotify_knob_at: Optional[float] = None
# Cover-art downloads in flight (held so they aren't garbage-collected).
_spotify_art_tasks: set[asyncio.Task] = set()


async def _set_spotify_muted(muted: bool) -> None:
    """Mute or unmute Soloist's output (its PipeWire sink). Best-effort:
    without PipeWire it only logs."""
    env = {**os.environ, "XDG_RUNTIME_DIR": SOLOIST_RUNTIME_DIR}
    try:
        proc = await asyncio.create_subprocess_exec(
            "wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1" if muted else "0",
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        if await asyncio.wait_for(proc.wait(), 2.0) != 0:
            log.warning("wpctl set-mute %s failed", muted)
    except (OSError, asyncio.TimeoutError) as exc:
        log.warning("Couldn't %s Spotify output: %s", "mute" if muted else "unmute", exc)


def _cancel_spotify_settle() -> None:
    global _spotify_settle_task
    if _spotify_settle_task is not None and not _spotify_settle_task.done():
        _spotify_settle_task.cancel()
    _spotify_settle_task = None


async def _start_spotify_settling() -> None:
    """A session started: mute until its volume settles."""
    global _spotify_volume_reset_pending, _spotify_target_volume
    _cancel_spotify_settle()
    _spotify_volume_reset_pending = True
    _spotify_target_volume = SPOTIFY_START_VOLUME
    await _set_spotify_muted(True)


async def _stop_spotify_settling() -> None:
    """Settled, or the session ended or was lost: unmute."""
    global _spotify_volume_reset_pending
    _cancel_spotify_settle()
    if _spotify_volume_reset_pending:
        _spotify_volume_reset_pending = False
        await _set_spotify_muted(False)


async def _settle_after_playing() -> None:
    global _spotify_volume_reset_pending
    await asyncio.sleep(SPOTIFY_SETTLE_SECONDS)
    _spotify_volume_reset_pending = False
    await _set_spotify_muted(False)


async def _spotify_knob(event: EncoderEvent) -> None:
    global _spotify_knob_at, _spotify_target_volume
    kind = event.get("event")
    if kind == "rotate":
        step = SPOTIFY_KNOB_STEP if event.get("direction") == "cw" else -SPOTIFY_KNOB_STEP
        if _spotify_volume_reset_pending:
            current = _spotify_target_volume
        else:
            current = receiver_state.spotify_volume
            if current is None:
                current = SPOTIFY_START_VOLUME
        volume = max(0, min(100, current + step))
        if _spotify_volume_reset_pending:
            # Still settling: this becomes the level the phone's own is
            # set back to.
            _spotify_target_volume = volume
        _spotify_knob_at = asyncio.get_running_loop().time()
        receiver_state.spotify_volume = volume
        await push_receiver()
        await spotify.set_volume(volume)
    elif kind == "click":
        if spotify.status in ("playing", "buffering"):
            await spotify.pause()
        else:
            await spotify.play()


async def _note_spotify_volume(volume) -> None:
    """A volume report from Soloist (the phone, or an echo of ours)."""
    if not isinstance(volume, int):
        return
    if _spotify_volume_reset_pending:
        volume = _spotify_target_volume  # about to be set back
    elif (
        _spotify_knob_at is not None
        and asyncio.get_running_loop().time() - _spotify_knob_at < SPOTIFY_KNOB_QUIET_SECONDS
    ):
        return
    if receiver_state.spotify_volume != volume:
        receiver_state.spotify_volume = volume
        if receiver_state.source == "spotify":
            await push_receiver()


async def _end_spotify_session() -> None:
    """Disconnect the phone and forget its track."""
    await spotify.deactivate()
    receiver_state.clear("spotify")


async def on_spotify_event(type_: str, msg: dict) -> None:
    global _spotify_was_active, _spotify_settle_task
    if "is_active" in msg and type_ in ("auth_state", "device_changed", "playback_state"):
        was, active = _spotify_was_active, bool(msg["is_active"])
        _spotify_was_active = active
        if active and was is False:
            # Someone picked the Pi: free the DAC now, before Soloist
            # opens it. Nothing may follow (nothing queued, or it fails):
            # hand back to NTS unless buffering/playing (via begin)
            # cancels this.
            log.warning("Spotify: Pi picked as the active device (%s)", type_)
            await _start_spotify_settling()
            await receiver_begin("spotify")
            _arm_receiver_pause_end("spotify")
        elif not active and type_ == "auth_state" and was is not None:
            # Accounts switching (logged out, then the new one logs in and
            # goes active): not an end by itself, but if nothing follows,
            # hand back to NTS.
            await _stop_spotify_settling()
            if receiver_state.source == "spotify":
                _arm_receiver_pause_end("spotify")
            return
        elif not active:
            if was:
                log.info("Spotify: Pi no longer the active device (%s)", type_)
            await _stop_spotify_settling()
            await receiver_end("spotify")
            receiver_state.clear("spotify")
            return
    if (
        type_ == "volume_changed"
        and _spotify_volume_reset_pending
        and msg.get("volume") != _spotify_target_volume
    ):
        await spotify.set_volume(_spotify_target_volume)
    if type_ in ("volume_changed", "playback_state") and "volume" in msg:
        await _note_spotify_volume(msg["volume"])
    status = msg.get("status") if type_ in ("playback_state", "playback_changed") else None
    if status in ("playing", "buffering"):
        await receiver_begin("spotify")
        if (
            status == "playing"
            and _spotify_volume_reset_pending
            and _spotify_settle_task is None
        ):
            _spotify_settle_task = asyncio.create_task(_settle_after_playing())
            await spotify.set_volume(_spotify_target_volume)
    elif status in ("paused", "idle") and receiver_state.source == "spotify":
        _arm_receiver_pause_end("spotify")
    if type_ in ("track_changed", "playback_state") and isinstance(msg.get("item"), dict):
        await _apply_spotify_item(msg["item"])


async def _apply_spotify_item(item: dict) -> None:
    """Load a Spotify track into its buffer, start fetching its cover,
    and show it if Spotify is in charge."""
    track = receiver_state.tracks["spotify"]
    previous_uri, had_art = track.uri, track.art is not None
    cover_url = receiver_state.set_spotify_item(item)
    uri = receiver_state.tracks["spotify"].uri
    if not cover_url and uri != previous_uri:
        # A new track with no cover: don't leave the old one showing.
        receiver_state.set_art("spotify", None)
    # playback_state repeats the item on every status change: fetch the
    # cover again only for a new track, or if the last fetch failed.
    same_track = bool(uri) and uri == previous_uri
    fetch_name = f"spotify-art:{uri}"
    fetching = any(t.get_name() == fetch_name for t in _spotify_art_tasks)
    if cover_url and not (same_track and (had_art or fetching)):
        task = asyncio.create_task(_fetch_spotify_art(cover_url, uri), name=fetch_name)
        _spotify_art_tasks.add(task)
        task.add_done_callback(_spotify_art_tasks.discard)
    if receiver_state.source == "spotify":
        await push_receiver()


async def _fetch_spotify_art(url: str, uri: str) -> None:
    try:
        art = await fetch_bytes(url, timeout=3.0)
        # The track may have changed (or the session ended) meanwhile.
        if not art or receiver_state.tracks["spotify"].uri != uri:
            return
        receiver_state.set_art("spotify", art)
        if receiver_state.source == "spotify":
            await push_receiver()
    except Exception:
        log.exception("Spotify cover art failed")


async def on_spotify_connect() -> None:
    """(Re)connected to Soloist. It sends every new client its auth_state
    and playback_state, which on_spotify_event takes as a snapshot: it
    syncs who's in charge but isn't a session starting, so it doesn't
    reset the volume (the backend may have restarted mid-session)."""
    global _spotify_was_active, _spotify_volume_reset_pending
    _spotify_was_active = None
    # Unmute whatever a lost connection (or a backend restart) left muted.
    _cancel_spotify_settle()
    _spotify_volume_reset_pending = False
    await _set_spotify_muted(False)


async def on_spotify_disconnect() -> None:
    """Lost Soloist's events (crashed, restarted or stopped): an
    is_active false may never come, so start the backstop. A reconnect
    that finds the session playing re-begins, which cancels it."""
    if receiver_state.source == "spotify":
        _arm_receiver_pause_end("spotify")


spotify = SpotifyClient(
    url="ws://127.0.0.1:3678",
    on_event=on_spotify_event,
    on_connect=on_spotify_connect,
    on_disconnect=on_spotify_disconnect,
)


def _cancel_pause_auto_stop() -> None:
    """Disarm the pause-auto-stop watchdog. Safe to call when nothing is
    armed."""
    global _pause_auto_stop_task
    if _pause_auto_stop_task is not None and not _pause_auto_stop_task.done():
        _pause_auto_stop_task.cancel()
    _pause_auto_stop_task = None


def _arm_pause_auto_stop() -> None:
    """(Re-)arm the watchdog. Cancels any prior arming so a flap of
    pause→resume→pause doesn't end up with two pending timers racing."""
    global _pause_auto_stop_task
    _cancel_pause_auto_stop()
    _pause_auto_stop_task = asyncio.create_task(_pause_auto_stop_runner())


async def _pause_auto_stop_runner() -> None:
    try:
        await asyncio.sleep(PAUSE_AUTO_STOP_SECONDS)
    except asyncio.CancelledError:
        return
    # Sanity gate: only fire if we are still in the paused state we were
    # armed for. The cancellation paths should prevent this from being
    # false, but the check costs nothing and protects against a missed
    # cancel.
    if not now_playing.get("paused"):
        return
    log.info("paused too long: stopping %s", _playing_desc())
    try:
        await player.stop()
    except Exception:
        pass
    _reset_now_playing()
    await push_now_playing()


async def on_mpv_event(event: dict) -> None:
    name = event.get("event")
    if name == "property-change":
        # Property-changes flow only matter while playing. While loading/idle/
        # error, mpv may still emit clears (time-pos→None, etc.) that would
        # spuriously overwrite a meaningful UI state.
        if now_playing["state"] != "playing":
            return
        prop = event.get("name")
        data = event.get("data")
        if prop == "time-pos":
            # mpv drops time-pos to None while a seek is in flight; keep
            # the last position so the progress bar doesn't blink out.
            if data is None:
                return
            # Throttle: only push when elapsed second actually advances.
            # Skip the broadcast entirely for live-style streams — they
            # don't render a progress bar so the once-per-second update
            # is pure DOM churn on the client.
            old = now_playing["elapsed"]
            now_playing["elapsed"] = data
            if now_playing.get("is_live"):
                return
            old_int = int(old) if old is not None else None
            new_int = int(data) if data is not None else None
            if new_int != old_int:
                await push_now_playing()
        elif prop == "duration":
            old = now_playing["duration"]
            now_playing["duration"] = data
            if now_playing.get("is_live"):
                return
            old_int = int(old) if old is not None else None
            new_int = int(data) if data is not None else None
            if new_int != old_int:
                await push_now_playing()
        elif prop == "pause":
            new_paused = bool(data)
            if new_paused != now_playing["paused"]:
                now_playing["paused"] = new_paused
                if new_paused:
                    _arm_pause_auto_stop()
                else:
                    _cancel_pause_auto_stop()
                await push_now_playing()
        return
    if name in ("file-loaded", "playback-restart"):
        # Watchdog cancellation already happened at the top of
        # _handle_play, which is the only path that initiates a load.
        if now_playing["state"] != "playing":
            now_playing["state"] = "playing"
            now_playing.pop("error_message", None)
            # Count a listen only once audio actually starts, so a play
            # that fails to resolve never shows up in Recent Listens.
            if now_playing.get("card_kind") == "episode" and now_playing.get("card_id"):
                asyncio.create_task(_record_listen(now_playing["card_id"]))
            await push_now_playing()
        return
    if name == "end-file":
        # No watchdog cancel here on purpose: a live-channel pause is
        # implemented by stopping mpv, which raises end-file reason=stop
        # *after* the handler already armed the watchdog. The cancel
        # paths that actually need to fire (resume / new play / explicit
        # stop / reset to idle) handle it themselves.
        reason = event.get("reason")
        if reason in ("eof", "error"):
            log.warning(
                "mpv ended %s: reason=%s file_error=%s",
                _playing_desc(), reason, event.get("file_error"),
            )
        else:
            log.info("mpv ended %s: reason=%s", _playing_desc(), reason)
        if reason == "error":
            now_playing["state"] = "error"
            now_playing["error_message"] = "Stream failed"
            await push_now_playing()
        elif reason == "eof":
            # Auto-advance to the next item in the queue if there is one;
            # otherwise reset to idle.
            if not _advance_queue():
                _reset_now_playing()
                await push_now_playing()
        # Other reasons (stop, quit, redirect) are silent — they happen on
        # loadfile-replacing-loadfile and shouldn't flap the UI to idle.
        return


def _advance_queue() -> bool:
    """Spawn play of the next queued item if one exists. Returns True iff a
    next item was queued (caller should NOT reset now_playing in that case)."""
    if _queue_index < 0 or _queue_index >= len(_queue) - 1:
        return False
    next_id = _queue[_queue_index + 1]
    asyncio.create_task(_handle_play(next_id))
    return True


def _reset_now_playing() -> None:
    global _current_card_id, _queue, _queue_index
    # Whatever brought us to idle (eof, explicit stop, auto-stop, error)
    # supersedes any pending pause watchdog.
    _cancel_pause_auto_stop()
    now_playing.update({
        "state": "idle",
        "title": "",
        "subtitle": "",
        "time_range": "",
        "location": "",
        "artwork": None,
        "elapsed": None,
        "duration": None,
        "paused": False,
        "is_live": False,
        "card_kind": "",
        "card_id": None,
    })
    now_playing.pop("error_message", None)
    _current_card_id = None
    _queue = []
    _queue_index = -1


def _parse_episode(entry: dict) -> Optional[dict]:
    """Flatten one of the live API's `now`/`next*` blocks into a single
    record. Returns None if the timestamps are missing/unparseable."""
    if not isinstance(entry, dict):
        return None
    starts = entry.get("start_timestamp") or ""
    ends = entry.get("end_timestamp") or ""
    try:
        start = datetime.fromisoformat(starts.replace("Z", "+00:00"))
        end = datetime.fromisoformat(ends.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    details = (entry.get("embeds") or {}).get("details") or {}
    return {
        "start": start,
        "end": end,
        "title": details.get("name") or entry.get("broadcast_title") or "",
        "artwork": _artwork(details.get("media") or {}),
        "location": _live_location(entry, details),
    }


async def _refresh_schedule() -> bool:
    """Fetch the live API and rebuild _schedule from now+next* per channel.
    Returns True on success."""
    global _schedule_attempted_at, _schedule_succeeded_at
    _schedule_attempted_at = time.monotonic()
    try:
        data = await asyncio.to_thread(nts.live)
    except Exception:
        return False
    new_schedule: dict[str, list[dict]] = {}
    for r in data.get("results", []):
        chan = r.get("channel_name")
        if not chan:
            continue
        episodes: list[dict] = []
        for key, entry in r.items():
            # `now` plus `next`, `next2`, `next3`, …
            if key == "now" or (isinstance(key, str) and key.startswith("next")):
                ep = _parse_episode(entry)
                if ep:
                    episodes.append(ep)
        episodes.sort(key=lambda e: e["start"])
        new_schedule[f"channel-{chan}"] = episodes
    if new_schedule:
        _schedule.clear()
        _schedule.update(new_schedule)
        _schedule_succeeded_at = time.monotonic()
        return True
    return False


def _current_episode(card_id: str, now_utc: datetime) -> Optional[dict]:
    for ep in _schedule.get(card_id, ()):  # already sorted by start
        if ep["start"] <= now_utc < ep["end"]:
            return ep
    return None


def _next_episode_boundary(now_utc: datetime) -> Optional[datetime]:
    """Soonest upcoming episode start across all channels."""
    upcoming = []
    for eps in _schedule.values():
        for ep in eps:
            if ep["start"] > now_utc:
                upcoming.append(ep["start"])
                break
    return min(upcoming) if upcoming else None


def _next_episode_for(card_id: str, now_utc: datetime) -> Optional[dict]:
    """Soonest upcoming episode for a single channel — used to surface the
    next show's artwork URL so the frontend can pre-warm the browser cache
    before the rollover."""
    for ep in _schedule.get(card_id, ()):
        if ep["start"] > now_utc:
            return ep
    return None


def _episode_time_range(ep: dict) -> str:
    return (
        f"{ep['start'].astimezone().strftime('%H:%M')}"
        f" - "
        f"{ep['end'].astimezone().strftime('%H:%M')}"
    )


def _apply_episodes() -> bool:
    """Sync _card_meta for every live channel against the current episode.
    Returns True if any meta or now_playing fields changed."""
    now_utc = datetime.now(timezone.utc)
    deck_changed = False
    for card_id in list(_schedule.keys()):
        ep = _current_episode(card_id, now_utc)
        if ep is None:
            continue
        chan_num = card_id.split("-", 1)[1] if "-" in card_id else ""
        new_title = ep["title"] or f"Channel {chan_num}"
        new_time_range = _episode_time_range(ep)
        new_location = ep["location"] or ""
        new_artwork = ep["artwork"]
        meta = _card_meta.setdefault(card_id, {})
        if (
            meta.get("title") != new_title
            or meta.get("time_range") != new_time_range
            or meta.get("location") != new_location
            or (new_artwork and meta.get("artwork") != new_artwork)
        ):
            meta["title"] = new_title
            meta["time_range"] = new_time_range
            meta["location"] = new_location
            if new_artwork:
                meta["artwork"] = new_artwork
            deck_changed = True
    return deck_changed


async def _sync_now_playing_from_meta() -> None:
    """If a live channel is the current playback, mirror its updated meta
    into now_playing so the Now Playing screen flips at the boundary."""
    cur_id = now_playing.get("card_id")
    if now_playing.get("card_kind") != "live" or not cur_id:
        return
    meta = _card_meta.get(cur_id) or {}
    changed = False
    for key in ("title", "time_range", "location"):
        val = meta.get(key, "")
        if val != now_playing.get(key):
            now_playing[key] = val
            changed = True
    art = meta.get("artwork")
    if art and art != now_playing.get("artwork"):
        now_playing["artwork"] = art
        changed = True
    if changed:
        await push_now_playing()


async def _refresh_and_apply() -> None:
    """Idempotent: refresh schedule (if missing or stale enough), reapply
    current-episode state, broadcast the live deck on change."""
    if not _schedule:
        await _refresh_schedule()
    if _apply_episodes():
        await broadcast_live_deck()
        await _sync_now_playing_from_meta()


async def broadcast_live_deck() -> None:
    cards = await asyncio.to_thread(_build_live_cards)
    await broadcast({
        "type": "deck_data",
        "deck_id": "live",
        "offset": 0,
        "cards": cards,
    })


def kick_schedule_refresh() -> None:
    """Wake the schedule loop now (e.g. after pause/resume or on scroll-mode
    entry). Safe to call from sync contexts."""
    _schedule_kick.set()


async def _live_schedule_loop() -> None:
    """Drive live-channel updates from the server clock, against an
    in-memory schedule periodically refreshed from the NTS API. Episodes
    flip exactly at start_timestamp — independent of NTS's own update
    lag."""
    while True:
        try:
            now_mono = time.monotonic()
            stale = (now_mono - _schedule_succeeded_at) > SCHEDULE_REFRESH_INTERVAL
            retry_due = (now_mono - _schedule_attempted_at) > SCHEDULE_RETRY_INTERVAL
            if stale and (_schedule_succeeded_at == 0 or retry_due):
                await _refresh_schedule()

            if _apply_episodes():
                await broadcast_live_deck()
                await _sync_now_playing_from_meta()

            # Sleep until the next event: episode boundary OR refresh
            # deadline OR an explicit kick.
            now_utc = datetime.now(timezone.utc)
            wait_secs = SCHEDULE_REFRESH_INTERVAL  # upper bound
            nb = _next_episode_boundary(now_utc)
            if nb is not None:
                wait_secs = min(
                    wait_secs,
                    (nb - now_utc).total_seconds() + EPISODE_BOUNDARY_SLACK,
                )
            if _schedule_succeeded_at:
                next_refresh_in = SCHEDULE_REFRESH_INTERVAL - (
                    time.monotonic() - _schedule_succeeded_at
                )
                wait_secs = min(wait_secs, next_refresh_in)
            wait_secs = max(1.0, wait_secs)

            try:
                await asyncio.wait_for(_schedule_kick.wait(), timeout=wait_secs)
                # Triggered: refresh forcefully on next iteration.
                _schedule_kick.clear()
                if await _refresh_schedule():
                    if _apply_episodes():
                        await broadcast_live_deck()
                        await _sync_now_playing_from_meta()
            except asyncio.TimeoutError:
                # Normal wakeup — boundary or refresh deadline.
                pass
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(SCHEDULE_RETRY_INTERVAL)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global AUDIO_CARD
    AUDIO_CARD = dac_card(pick_audio_device())
    saved = state.load_volume()
    if saved is not None:
        now_playing["volume"] = saved
    await encoder.start(on_encoder_event)
    await dimmer.start()
    await player.start(on_mpv_event)
    await player.set_volume(now_playing["volume"])
    # Populate the schedule before any websocket can connect, so the first
    # `request_deck` for `live` returns real data rather than an empty list.
    await _refresh_schedule()
    _apply_episodes()
    schedule_task = asyncio.create_task(_live_schedule_loop())
    recent_task = asyncio.create_task(_recent_refresh_loop())
    metadata_reader = MetadataReader(AIRPLAY_METADATA_PIPE, on_metadata_item)
    metadata_reader.start()
    spotify.start()
    try:
        yield
    finally:
        await spotify.close()
        await metadata_reader.stop()
        for task in (schedule_task, recent_task):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await dimmer.shutdown()
        await player.shutdown()


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def no_cache_kiosk_assets(request, call_next):
    # Kiosk-only app on a local network — caching the index/JS/CSS just
    # makes iteration painful (Chromium serves stale files until reboot).
    # The 'no-store' tells the browser to never persist these responses,
    # so subsequent reloads always fetch fresh from the backend.
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html")


def _require_loopback(request: Request) -> None:
    host = request.client.host if request.client else None
    if host not in _LOOPBACK_HOSTS:
        raise HTTPException(status_code=403)


@app.post("/receiver/airplay/begin")
async def airplay_begin(request: Request) -> dict:
    _require_loopback(request)
    await receiver_begin("airplay")
    return {"ok": True}


@app.post("/receiver/airplay/end")
async def airplay_end(request: Request) -> dict:
    _require_loopback(request)
    await receiver_end("airplay")
    return {"ok": True}


@app.get("/receiver/artwork")
def receiver_artwork() -> Response:
    track = receiver_state.display()
    if not track.art:
        raise HTTPException(status_code=404)
    return Response(
        track.art,
        media_type=track.art_type,
        headers={"Cache-Control": "no-store"},
    )


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    connections.add(ws)
    try:
        # Sync newly-connected clients to current state.
        await ws.send_text(json.dumps({"type": "now_playing", **now_playing}))
        await ws.send_text(json.dumps(receiver_state.message()))
        if _schedule:
            await ws.send_text(json.dumps({
                "type": "deck_data",
                "deck_id": "live",
                "offset": 0,
                "cards": _build_live_cards(),
            }))
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            await handle_message(ws, msg)
    except WebSocketDisconnect:
        pass
    finally:
        connections.discard(ws)


async def _send_deck(ws: WebSocket, deck_id: Optional[str], offset: int) -> None:
    try:
        deck = await asyncio.to_thread(build_deck, deck_id, offset)
        await ws.send_text(json.dumps({"type": "deck_data", **deck}))
    except Exception:
        # WS could have closed mid-fetch; nothing useful to report here.
        pass


# Messages that would make NTS play or change its volume. Ignored while
# a receiver (AirPlay) has the DAC.
_PLAYBACK_MESSAGES = {"play", "pause", "resume", "stop", "set_volume", "seek"}


# ── Seeking ─────────────────────────────────────────────────────────

# Never seek right up to the end: landing on EOF ends the file, which
# advances the queue (or resets to idle) instead of playing the last bit.
SEEK_END_MARGIN = 1.0


class SeekError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def parse_timecode(value) -> float:
    """Seconds from a number (90, 12.5, "90") or a clock string
    ("12:30", "1:02:03", "0:05.5"). Raises ValueError otherwise."""
    if isinstance(value, bool):
        raise ValueError("not a timecode")
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip()
        # A leading sign applies to the whole timecode: "-1:30" is -90s.
        sign = -1.0 if text.startswith("-") else 1.0
        if text[:1] in ("-", "+"):
            text = text[1:]
        parts = text.split(":")
        if not 1 <= len(parts) <= 3:
            raise ValueError("not a timecode")
        seconds = 0.0
        for part in parts:
            if part.strip()[:1] in ("-", "+"):
                raise ValueError("not a timecode")
            seconds = seconds * 60 + float(part)  # ValueError on "" / "abc"
        seconds *= sign
    else:
        raise ValueError("not a timecode")
    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        raise ValueError("not a timecode")
    return seconds


async def seek(position=None, delta=None) -> dict:
    """Seek the current episode. Give exactly one of `position` (absolute
    timecode, see parse_timecode) or `delta` (± seconds from now). The
    target is clamped to [0, duration - SEEK_END_MARGIN]. Raises SeekError
    (status 400 bad input, 409 nothing seekable, 502 mpv refused)."""
    if (position is None) == (delta is None):
        raise SeekError(400, "give exactly one of 'position' or 'delta'")
    try:
        amount = parse_timecode(position if position is not None else delta)
    except ValueError:
        raise SeekError(400, "position/delta must be seconds or a [h:]mm:ss timecode")

    if receiver_state.source:
        raise SeekError(409, f"{receiver_state.source} is playing")
    duration = now_playing.get("duration")
    if (
        now_playing["state"] != "playing"
        or now_playing.get("is_live")
        or _is_live_card(_current_card_id)
        or not duration
    ):
        raise SeekError(409, "nothing seekable is playing")

    if position is None:
        amount += now_playing.get("elapsed") or 0.0
    target = max(0.0, min(amount, duration - SEEK_END_MARGIN))

    reply = await player.seek(target)
    if reply.get("error") != "success":
        raise SeekError(502, f"mpv: {reply.get('error')}")
    dimmer.on_activity()
    # Show the new position now rather than at mpv's next time-pos tick.
    now_playing["elapsed"] = target
    await push_now_playing()
    return {"ok": True, "position": target, "duration": duration}


@app.post("/seek")
async def seek_endpoint(body: dict = Body(...)) -> dict:
    """POST {"position": 754 | "12:34" | "1:02:03"} or {"delta": 30 | -30}."""
    return await _seek_http(body.get("position"), body.get("delta"))


# GET forms, so a browser address bar or a bare `curl` can drive it:
#   /seek/15  /seek/-30  /seek/+15  /seek/-1:30   → skip by that much
#   /seek/to/45:00  /seek/to/2700                 → jump to that time
@app.get("/seek/to/{timecode}")
async def seek_to(timecode: str) -> dict:
    return await _seek_http(position=timecode)


@app.get("/seek/{amount}")
async def seek_by(amount: str) -> dict:
    return await _seek_http(delta=amount)


async def _seek_http(position=None, delta=None) -> dict:
    try:
        return await seek(position, delta)
    except SeekError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)


def _ws_client(ws) -> str:
    client = getattr(ws, "client", None)
    return f"{client.host}" if client else "?"


async def handle_message(ws: WebSocket, msg: dict) -> None:
    msg_type = msg.get("type")
    if receiver_state.source and msg_type in _PLAYBACK_MESSAGES:
        return
    if msg_type == "ready":
        # Frontend signals it has rendered. One-shot fade-up from the dark
        # boot state; subsequent "ready" messages (reconnects, extra LAN
        # clients) are ignored by the dimmer.
        dimmer.on_kiosk_ready()
        return
    if msg_type == "encoder":
        # WebSocket-sourced encoder events (keyboard / wheel from any
        # browser) feed straight into on_encoder_event — same path the
        # GPIO encoder uses on the Pi. Lets a remote browser drive the
        # Pi UI alongside the physical encoder; both sources broadcast
        # to all connected clients so they stay in sync, and only the
        # sending client is told to act on them (see broadcast_encoder).
        event = {k: v for k, v in msg.items() if k not in ("type", "act")}
        await on_encoder_event(event, origin=ws)
        return
    if msg_type == "request_deck":
        # Fire-and-forget — building a deck can stall on yt-dlp/nts.live HTTP
        # for seconds, and we don't want to block subsequent encoder events on
        # the same WS. The frontend tolerates out-of-order responses via the
        # nextOffset check in handleDeckData.
        deck_id = msg.get("deck_id")
        offset = int(msg.get("offset") or 0)
        asyncio.create_task(_send_deck(ws, deck_id, offset))
        return
    if msg_type == "play":
        # Fire-and-forget: yt-dlp resolution can take seconds; don't block the
        # message loop or encoder events would queue up behind it.
        card_id = msg.get("card_id")
        queue = msg.get("queue") if isinstance(msg.get("queue"), list) else None
        asyncio.create_task(_handle_play(card_id, queue))
        kick_schedule_refresh()
        return
    if msg_type == "stop":
        log.info("stop from %s: %s", _ws_client(ws), _playing_desc())
        await player.stop()
        _reset_now_playing()
        await push_now_playing()
        return
    if msg_type == "pause":
        # Live-style streams (channels + mixtapes) can't be meaningfully
        # paused — buffered audio diverges from the live edge. Stop the
        # stream instead and surface as paused; resume re-issues play.
        if _is_live_card(_current_card_id):
            log.info("pause from %s: stopping live %s", _ws_client(ws), _playing_desc())
            await player.stop()
            now_playing["paused"] = True
            # mpv property-change won't fire for this synthetic pause —
            # arm the watchdog directly.
            _arm_pause_auto_stop()
            await push_now_playing()
        else:
            # Non-live: mpv's pause property flips and the watchdog is
            # armed inside on_mpv_event's property-change branch.
            await player.pause()
        kick_schedule_refresh()
        return
    if msg_type == "resume":
        if _is_live_card(_current_card_id) and now_playing.get("paused"):
            asyncio.create_task(_handle_play(_current_card_id))
        else:
            await player.resume()
        kick_schedule_refresh()
        return
    if msg_type == "set_volume":
        try:
            value = int(msg.get("value"))
        except (TypeError, ValueError):
            return
        value = max(0, min(100, value))
        now_playing["volume"] = value
        await player.set_volume(value)
        await asyncio.to_thread(state.save_volume, value)
        await push_now_playing()
        return
    if msg_type == "seek":
        try:
            await seek(msg.get("position"), msg.get("delta"))
        except SeekError as exc:
            log.info("seek refused: %s", exc.detail)
        return


async def _handle_play(card_id: Optional[str], queue: Optional[list[str]] = None) -> None:
    global _current_card_id, _queue, _queue_index
    # A new play overrides any prior paused-stream watchdog. Belt-and-
    # braces with the file-loaded path in on_mpv_event, since loadfile
    # may take seconds (yt-dlp) and we don't want a 14m59s-old timer
    # firing mid-load.
    _cancel_pause_auto_stop()
    _current_card_id = card_id
    if queue is not None:
        # User-initiated play: queue context refreshed.
        _queue = list(queue)
    if card_id and card_id in _queue:
        _queue_index = _queue.index(card_id)
    else:
        _queue_index = -1
    meta = _card_meta.get(card_id or "", {})
    now_playing["state"] = "loading"
    now_playing["title"] = meta.get("title") or ""
    now_playing["subtitle"] = meta.get("subtitle") or ""
    now_playing["time_range"] = meta.get("time_range") or ""
    now_playing["location"] = meta.get("location") or ""
    now_playing["artwork"] = meta.get("artwork")
    now_playing["elapsed"] = None
    now_playing["duration"] = None
    now_playing["paused"] = False
    now_playing["is_live"] = _is_live_card(card_id)
    now_playing["card_kind"] = _card_kind(card_id)
    now_playing["card_id"] = card_id
    now_playing.pop("error_message", None)
    await push_now_playing()
    if card_id and card_id.startswith("episode:") and not meta.get("title"):
        asyncio.create_task(_fill_episode_meta(card_id))

    log.info("play %s", card_id)
    url = await asyncio.to_thread(resolve_play_url, card_id)
    # AirPlay started while we were resolving: it wins. Checked before
    # the DAC check below, which would otherwise see AirPlay holding the
    # DAC and drop the session that just took over.
    if receiver_state.source:
        return
    if url is None:
        log.warning("play %s: no stream URL", card_id)
        now_playing["state"] = "error"
        now_playing["error_message"] = "Not available"
        await push_now_playing()
        return
    if await _release_receivers_for_nts():
        await wait_dac_free(AUDIO_CARD, timeout=2.0, allow=frozenset({"mpv"}))
    # A receiver may have started while we were stopping the others; if
    # so it wins, and begin has already reset now_playing.
    if receiver_state.source:
        return
    try:
        await player.play(url)
    except Exception as exc:
        log.warning("play %s: mpv refused: %s", card_id, exc)
        now_playing["state"] = "error"
        now_playing["error_message"] = f"Playback error: {exc}"
        await push_now_playing()


async def _fill_episode_meta(card_id: str) -> None:
    """Look up the title/subtitle/artwork of an episode played from a deck
    this process never built. _card_meta lives in memory, so after a
    backend restart a UI still holding its old decks would otherwise play
    with a blank title. Runs alongside the (slow) stream resolve."""
    path = card_id[len("episode:"):]
    try:
        data = await asyncio.to_thread(nts.episode, path)
    except Exception:
        log.warning("episode lookup failed for %s", path, exc_info=True)
        return
    # A full episode response has the same shape as a collection item, so
    # build the card the same way a deck would (also caches its audio URL).
    card = _episode_card(_normalize_collection_item(data))
    _remember_meta(card)
    if now_playing.get("card_id") != card_id or receiver_state.source:
        return  # moved on while we were fetching
    now_playing["title"] = card["label"]
    now_playing["subtitle"] = card["subtitle"]
    now_playing["artwork"] = card["artwork"]
    await push_now_playing()


async def _release_receivers_for_nts() -> bool:
    """Before NTS plays: ask whichever receiver still holds the DAC (a
    paused AirPlay or Spotify session) to let go, and end any Spotify
    session even if it doesn't hold the DAC (paused Spotify doesn't, but
    would fail to resume later). Stops as soon as a receiver takes over.
    True if anything was asked to stop."""
    stopped = False
    spotify_stopped = False
    owner = dac_owner_name(AUDIO_CARD)
    if owner is not None and owner != "mpv":
        # Ask the owner to let go: AirPlay unless it's Spotify's
        # PipeWire, Spotify unless it's shairport-sync (so an unknown
        # owner gets both, best-effort).
        if owner != RECEIVER_OWNER["spotify"]:
            await drop_airplay_session()
            receiver_state.clear("airplay")
            stopped = True
        if owner != RECEIVER_OWNER["airplay"] and not receiver_state.source:
            await _end_spotify_session()
            stopped = spotify_stopped = True
    if (
        not spotify_stopped
        and not receiver_state.source
        and spotify.active
    ):
        await _end_spotify_session()
        stopped = True
    return stopped


def resolve_play_url(card_id: Optional[str]) -> Optional[str]:
    if not card_id:
        return None
    if card_id in LIVE_STREAMS:
        return LIVE_STREAMS[card_id]
    if card_id.startswith("mixtape:"):
        alias = card_id.split(":", 1)[1]
        for m in nts.mixtapes().get("results", []):
            if m.get("mixtape_alias") == alias:
                return m.get("audio_stream_endpoint")
        return None
    if card_id.startswith("episode:"):
        path = card_id[len("episode:"):]
        soundcloud_url = _episode_audio.get(path)
        if soundcloud_url is None:
            try:
                data = nts.episode(path)
            except Exception:
                return None
            _episode_info.setdefault(path, _episode_info_from(data))
            sources = data.get("audio_sources") or []
            if sources:
                soundcloud_url = sources[0].get("url")
                if soundcloud_url:
                    _episode_audio[path] = soundcloud_url
        if soundcloud_url:
            return resolver.resolve(soundcloud_url)
    return None


def build_deck(deck_id: Optional[str], offset: int = 0) -> dict:
    if deck_id == "root":
        return _build_root_deck()
    if deck_id == "live":
        return {"deck_id": "live", "cards": _build_live_cards()}
    if deck_id == "mixtapes":
        return {"deck_id": "mixtapes", "cards": _build_mixtape_cards()}
    if deck_id == "genres":
        return _build_genres_deck()
    if deck_id and deck_id.startswith("genre:"):
        return _build_genre_detail_deck(deck_id[len("genre:"):])
    if deck_id == "moods":
        return _build_moods_deck()
    if deck_id == "explore":
        return _build_explore_deck()
    if deck_id in COLLECTION_DECKS:
        cfg = COLLECTION_DECKS[deck_id]
        return _build_collection_deck(
            deck_id, cfg["slug"], offset, cfg["paginate"], cfg["max_items"]
        )
    if deck_id and (deck_id.startswith("episodes:genre:") or deck_id.startswith("episodes:mood:")):
        return _build_episodes_deck(deck_id, offset)
    if recent_decks.is_recent_deck(deck_id):
        return _build_recent_deck(deck_id)
    return {"deck_id": deck_id, "cards": [], "error": "unknown deck"}


def _back_card() -> dict:
    return {"id": "back", "label": "Back", "kind": "back"}


def _back_to_top_card() -> dict:
    return {"id": "back-to-top", "label": "Back to Top", "kind": "back-to-top"}


def _artwork(media: dict) -> Optional[str]:
    return media.get("picture_medium_large") or media.get("picture_large")


def _episode_artwork(image: dict) -> Optional[str]:
    return image.get("medium_large") or image.get("large")


def _remember_meta(card: dict) -> None:
    _card_meta[card["id"]] = {
        "title": card.get("label") or "",
        "subtitle": card.get("subtitle") or "",
        "artwork": card.get("artwork"),
    }


def _format_time_range(starts: str, ends: str) -> str:
    """Convert NTS' ISO timestamps into a local 'HH:MM–HH:MM' string,
    or empty if either side is missing / unparseable."""
    try:
        s = datetime.fromisoformat(starts.replace("Z", "+00:00")) if starts else None
        e = datetime.fromisoformat(ends.replace("Z", "+00:00")) if ends else None
    except ValueError:
        return ""
    if not s or not e:
        return ""
    s_local = s.astimezone()
    e_local = e.astimezone()
    return f"{s_local.strftime('%H:%M')} - {e_local.strftime('%H:%M')}"


def _live_location(now: dict, details: dict) -> str:
    """Pull the location for a live broadcast, falling back through the
    plausible fields. NTS isn't fully consistent — short form is preferred."""
    return (
        details.get("location_long")
        or now.get("location_long")
        or details.get("location_short")
        or now.get("location_short")
        or ""
    )


def _build_root_deck() -> dict:
    return {
        "deck_id": "root",
        "cards": [
            {"id": "now-playing", "label": "Now Playing", "kind": "now-playing"},
            {"id": "channel-1", "label": "Channel 1", "kind": "play"},
            {"id": "channel-2", "label": "Channel 2", "kind": "play"},
            {"id": "enter:explore", "label": "Explore", "kind": "enter-deck", "deck": "explore"},
            _back_to_top_card(),
        ],
    }


def _build_explore_deck() -> dict:
    """Top-level grouping page for everything that isn't a live channel
    or the now-playing display: mixtapes, moods, picks, latest, genres,
    recent listens. The UIs show these two to a page, in order.

    Each card carries a representative artwork URL pulled from its target
    deck — gives the EXPLORE banners distinct backgrounds. nts.* calls
    are cached upstream so the cost is amortised. Genres carry no artwork
    (NTS doesn't surface one); the frontend falls back to the tiled NTS
    pattern in that case."""

    def _first_with_art(cards: list[dict]) -> Optional[str]:
        for c in cards:
            if c.get("artwork"):
                return c["artwork"]
        return None

    try:
        mixtapes_art = _first_with_art(_build_mixtape_cards())
    except Exception:
        mixtapes_art = None
    try:
        picks = _build_collection_deck("nts-picks", "nts-picks", 0, False, None)
        picks_art = _first_with_art(picks.get("cards", []))
    except Exception:
        picks_art = None
    try:
        latest = _build_collection_deck("latest", "recently-added", 0, True, 120)
        latest_art = _first_with_art(latest.get("cards", []))
    except Exception:
        latest_art = None
    try:
        moods_results = nts.moods().get("results", [])
        moods_art = next(
            (
                (m.get("image") or {}).get("medium_large")
                or (m.get("image") or {}).get("large")
                for m in moods_results
                if m.get("image")
            ),
            None,
        )
    except Exception:
        moods_art = None
    try:
        # The newest listen's artwork; None (pattern bg) when there are none.
        recent_art = next((l["artwork"] for l in recent.listens() if l.get("artwork")), None)
    except Exception:
        recent_art = None

    return {
        "deck_id": "explore",
        "cards": [
            {"id": "enter:mixtapes",  "label": "Mixtapes",  "subtitle": "Always on, always different", "kind": "enter-deck", "deck": "mixtapes",  "artwork": mixtapes_art},
            {"id": "enter:moods",     "label": "Moods",     "subtitle": "Set the tone",                "kind": "enter-deck", "deck": "moods",     "artwork": moods_art},
            {"id": "enter:nts-picks", "label": "NTS Picks", "subtitle": "Staff favourites",            "kind": "enter-deck", "deck": "nts-picks", "artwork": picks_art},
            {"id": "enter:latest",    "label": "Latest",    "subtitle": "Recently added",              "kind": "enter-deck", "deck": "latest",    "artwork": latest_art},
            {"id": "enter:genres",    "label": "Genres",    "subtitle": "Browse by sound",             "kind": "enter-deck", "deck": "genres",    "artwork": None},
            {"id": "enter:recent",    "label": "Recent Listens", "subtitle": "Played this week",       "kind": "enter-deck", "deck": "recent",    "artwork": recent_art},
        ],
    }


def _build_live_cards() -> list[dict]:
    """Render the Live deck from the in-memory schedule. The schedule loop
    owns refreshing _schedule; this is a pure read."""
    cards: list[dict] = [_back_card()]
    now_utc = datetime.now(timezone.utc)
    for card_id in sorted(_schedule.keys()):
        chan = card_id.split("-", 1)[1] if "-" in card_id else "?"
        ep = _current_episode(card_id, now_utc)
        nxt = _next_episode_for(card_id, now_utc)
        title = (ep["title"] if ep else "") or f"Channel {chan}"
        time_range = _episode_time_range(ep) if ep else ""
        location = (ep["location"] if ep else "") or ""
        artwork = ep["artwork"] if ep else None
        next_artwork = nxt["artwork"] if nxt else None
        cards.append({
            "id": card_id,
            "label": f"Channel {chan}",
            "subtitle": title if ep else "",
            "time_range": time_range,
            "location": location,
            "artwork": artwork,
            # Pre-warm hint: the artwork URL of the soonest upcoming
            # episode. Frontend Image()-preloads it so the bg-image swap
            # at the rollover boundary hits the browser cache.
            "next_artwork": next_artwork,
            "kind": "play",
        })
    cards.append(_back_to_top_card())
    return cards


def _build_mixtape_cards() -> list[dict]:
    cards: list[dict] = [_back_card()]
    try:
        data = nts.mixtapes()
    except Exception:
        data = {"results": []}
    for m in data.get("results", []):
        alias = m.get("mixtape_alias") or ""
        card = {
            "id": f"mixtape:{alias}",
            "label": m.get("title") or alias,
            "subtitle": m.get("subtitle") or "",
            "artwork": _artwork(m.get("media") or {}),
            "kind": "play",
        }
        _remember_meta(card)
        cards.append(card)
    cards.append(_back_to_top_card())
    return cards


def _build_genres_deck() -> dict:
    cards: list[dict] = [_back_card()]
    try:
        data = nts.genres()
    except Exception:
        data = {"results": []}
    # NTS returns genres in numeric id order; sort by name so the
    # top-level reads alphabetically (matching the subgenre lists,
    # which the API already returns alphabetised).
    genres = sorted(
        data.get("results", []),
        key=lambda g: (g.get("name") or "").lower(),
    )
    for g in genres:
        gid = g.get("id") or ""
        cards.append({
            "id": f"enter:genre:{gid}",
            "label": g.get("name") or gid,
            "kind": "enter-deck",
            "deck": f"genre:{gid}",
        })
    cards.append(_back_to_top_card())
    return {"deck_id": "genres", "cards": cards}


def _build_genre_detail_deck(genre_id: str) -> dict:
    cards: list[dict] = [_back_card()]
    try:
        data = nts.genres()
    except Exception:
        data = {"results": []}
    genre = next((g for g in data.get("results", []) if g.get("id") == genre_id), None)
    if genre is not None:
        cards.append({
            "id": f"enter:episodes:genre:{genre_id}",
            "label": f"All {genre.get('name', genre_id)}",
            "kind": "enter-deck",
            "deck": f"episodes:genre:{genre_id}",
        })
        for sub in genre.get("subgenres") or []:
            sub_id = sub.get("id") or ""
            cards.append({
                "id": f"enter:episodes:genre:{sub_id}",
                "label": sub.get("name") or sub_id,
                "kind": "enter-deck",
                "deck": f"episodes:genre:{sub_id}",
            })
    cards.append(_back_to_top_card())
    return {"deck_id": f"genre:{genre_id}", "cards": cards}


def _build_moods_deck() -> dict:
    cards: list[dict] = [_back_card()]
    try:
        data = nts.moods()
    except Exception:
        data = {"results": []}
    for m in data.get("results", []):
        mid = m.get("id") or ""
        image = m.get("image") or {}
        cards.append({
            "id": f"enter:episodes:mood:{mid}",
            "label": m.get("name") or mid,
            "subtitle": m.get("description") or "",
            "artwork": image.get("medium_large") or image.get("large"),
            "kind": "enter-deck",
            "deck": f"episodes:mood:{mid}",
        })
    cards.append(_back_to_top_card())
    return {"deck_id": "moods", "cards": cards}


def _normalize_collection_item(r: dict) -> dict:
    """Adapt a /collections/{slug} item into the same shape that
    _episode_card consumes from /search/episodes. Saves us writing
    a parallel card builder for what's essentially the same row."""
    show = r.get("show_alias") or ""
    ep = r.get("episode_alias") or ""
    path = f"shows/{show}/episodes/{ep}" if show and ep else ""
    media = r.get("media") or {}
    broadcast = r.get("broadcast") or ""
    local_date = broadcast[:10] if broadcast else ""  # YYYY-MM-DD slice
    return {
        "article": {"path": path},
        "title": r.get("name") or "Episode",
        "local_date": local_date,
        "location": r.get("location_short") or r.get("location_long") or "",
        # _episode_artwork looks at medium_large / large keys; map the
        # collection's background_* fields onto those.
        "image": {
            "medium_large": media.get("background_medium_large"),
            "large": media.get("background_large"),
        },
        "audio_sources": r.get("audio_sources") or [],
        "genres": r.get("genres") or [],
    }


def _build_collection_deck(
    deck_id: str, slug: str, offset: int, paginate: bool, max_items: Optional[int]
) -> dict:
    # API caps page size at 12 regardless of what you request.
    PAGE = 12
    try:
        data = nts.collection(slug, offset=offset)
    except Exception:
        data = {"results": []}

    items = data.get("results") or []
    rs = (data.get("metadata") or {}).get("resultset") or {}
    total = rs.get("count")

    if not paginate:
        has_more = False
    elif max_items is not None and (offset + PAGE) >= max_items:
        # Local cap on otherwise-unbounded collections (e.g. recently-added
        # has tens of thousands of items). Past this point further pagination
        # would just push the user past anything meaningfully "recent".
        has_more = False
    elif total is not None:
        has_more = (offset + PAGE) < int(total)
    else:
        # Fallback when the endpoint doesn't report total: keep going
        # until we see a short page.
        has_more = len(items) >= PAGE

    content_cards = [_episode_card(_normalize_collection_item(r)) for r in items]

    if offset == 0:
        cards = [_back_card(), *content_cards, _back_to_top_card()]
    else:
        cards = content_cards

    return {
        "deck_id": deck_id,
        "offset": offset,
        "has_more": has_more,
        "cards": cards,
    }


def _build_episodes_deck(deck_id: str, offset: int) -> dict:
    if deck_id.startswith("episodes:genre:"):
        filter_key = "genres[]"
        filter_value = deck_id[len("episodes:genre:"):]
    elif deck_id.startswith("episodes:mood:"):
        filter_key = "moods[]"
        filter_value = deck_id[len("episodes:mood:"):]
    else:
        return {"deck_id": deck_id, "cards": [], "error": "bad filter"}

    try:
        data = nts.search_episodes(filter_key, filter_value, offset, PAGE_SIZE)
    except Exception:
        data = {"results": [], "metadata": {"resultset": {"count": 0}}}

    rs = (data.get("metadata") or {}).get("resultset") or {}
    total = int(rs.get("count") or 0)
    has_more = (offset + PAGE_SIZE) < total

    content_cards = [_episode_card(r) for r in data.get("results", [])]

    if offset == 0:
        cards = [_back_card(), *content_cards, _back_to_top_card()]
    else:
        cards = content_cards

    return {
        "deck_id": deck_id,
        "offset": offset,
        "has_more": has_more,
        "cards": cards,
    }


def _episode_card(r: dict) -> dict:
    path = (r.get("article") or {}).get("path", "").lstrip("/")
    title = r.get("title") or "Episode"
    parts = [p for p in (r.get("local_date") or "", r.get("location") or "") if p]
    subtitle = " · ".join(parts)
    artwork = _episode_artwork(r.get("image") or {})
    if path:
        _episode_info[path] = {
            "location": r.get("location") or "",
            "genre_ids": [g["id"] for g in r.get("genres") or [] if g.get("id")],
        }
    sources = r.get("audio_sources") or []
    if sources:
        url = sources[0].get("url")
        if path and url:
            _episode_audio[path] = url
        card = {
            "id": f"episode:{path}",
            "label": title,
            "subtitle": subtitle,
            "artwork": artwork,
            "kind": "play",
        }
        _remember_meta(card)
        return card
    return {
        "id": f"episode:{path}",
        "label": title,
        "subtitle": (subtitle + " · Not available").strip(" ·"),
        "artwork": artwork,
        "kind": "unplayable",
    }


# ── Recent Listens ────────────────────────────────────────────────


def _episode_info_from(data: dict) -> dict:
    """Recording details from a full /shows/<show>/episodes/<ep> response."""
    media = data.get("media") or {}
    return {
        "location": data.get("location_long") or data.get("location_short") or "",
        "genre_ids": [g["id"] for g in data.get("genres") or [] if g.get("id")],
        "title": data.get("name") or "",
        "artwork": media.get("background_medium_large") or media.get("background_large"),
    }


def _fetch_episode_info(path: str) -> Optional[dict]:
    """Fallback when an episode was played without passing through a deck
    we built (so _episode_info has nothing for it). None on failure, so
    the caller doesn't cache an empty result."""
    try:
        return _episode_info_from(nts.episode(path))
    except Exception:
        return None


async def _record_listen(card_id: str) -> None:
    try:
        path = card_id[len("episode:"):]
        meta = _card_meta.get(card_id) or {}
        info = _episode_info.get(path)
        if info is None or not (meta.get("title") or info.get("title")):
            fetched = await asyncio.to_thread(_fetch_episode_info, path)
            if fetched is not None:
                # Keep anything a deck already told us; fill in the rest.
                info = {**fetched, **{k: v for k, v in (info or {}).items() if v}}
                _episode_info[path] = info
        info = info or {}
        # Empty values are fine: recent.record keeps what an earlier listen
        # stored rather than overwriting it with blanks.
        await asyncio.to_thread(
            recent.record,
            path,
            meta.get("title") or info.get("title") or "",
            meta.get("artwork") or info.get("artwork"),
            info.get("location") or "",
            info.get("genre_ids") or [],
        )
        await broadcast_recent_decks()
    except Exception:
        log.exception("recording recent listen failed for %s", card_id)


def _recent_taxonomy() -> dict:
    try:
        return nts.genres()
    except Exception:
        return {}


def _recent_deck_from(deck_id: str, listens: list[dict], taxonomy: dict) -> dict:
    deck = recent_decks.build(
        deck_id, listens, taxonomy, RECENT_GROUPING, datetime.now().astimezone()
    )
    # Prime play metadata so playing from Recent shows title/artwork on
    # Now Playing and re-records with genres, even after a restart. Only
    # where nothing is known yet: the Recent subtitle ("Listened today")
    # must not replace another deck's air-date line on Now Playing.
    by_path = {l["path"]: l for l in listens}
    for card in deck["cards"]:
        if card.get("kind") != "play":
            continue
        listen = by_path.get(card["id"][len("episode:"):])
        if listen is None:
            continue
        # Blank stored fields (an earlier fetch failed) are left unprimed
        # so the next play fetches the episode again.
        if listen["title"]:
            _card_meta.setdefault(card["id"], {
                "title": listen["title"],
                "subtitle": listen["location"],
                "artwork": listen["artwork"],
            })
        if listen["genre_ids"]:
            _episode_info.setdefault(listen["path"], {
                "location": listen["location"],
                "genre_ids": listen["genre_ids"],
            })
    return deck


# Every recent* deck id a client has asked for or been sent. A UI keeps
# its copy of a deck until that id is sent again, so a deck that empties
# (its listens aged out) must still be re-sent, as the empty state.
_recent_served_ids: set[str] = set()


def _build_recent_deck(deck_id: str) -> dict:
    _recent_served_ids.add(deck_id)
    return _recent_deck_from(deck_id, recent.listens(), _recent_taxonomy())


def _build_all_recent_decks() -> list[dict]:
    listens = recent.listens()
    taxonomy = _recent_taxonomy()
    current = recent_decks.all_deck_ids(listens, taxonomy, RECENT_GROUPING)
    ids = current + sorted(_recent_served_ids.difference(current))
    _recent_served_ids.update(current)
    return [_recent_deck_from(d, listens, taxonomy) for d in ids]


async def broadcast_recent_decks() -> None:
    """Push every Recent Listens deck to all clients after a new listen.
    Both UIs re-render any deck they're showing when its data arrives,
    so this keeps the page current without the UI asking."""
    decks = await asyncio.to_thread(_build_all_recent_decks)
    for deck in decks:
        await broadcast({"type": "deck_data", "offset": 0, **deck})
    # The Recent Listens explore card shows the newest listen's artwork.
    await broadcast_explore_deck()


async def broadcast_explore_deck() -> None:
    deck = await asyncio.to_thread(_build_explore_deck)
    await broadcast({"type": "deck_data", "offset": 0, **deck})


async def _recent_refresh_loop() -> None:
    """Re-send the Recent decks when they change on their own: at local
    midnight ("Listened today" becomes a weekday) and when the oldest
    listen passes the retention window. New listens broadcast directly."""
    while True:
        try:
            listens = await asyncio.to_thread(recent.listens)
            wait = recent_decks.seconds_until_refresh(
                listens, datetime.now().astimezone(), recent.RETENTION_SECONDS
            )
            await asyncio.sleep(wait)
            await broadcast_recent_decks()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("recent listens refresh failed")
            await asyncio.sleep(SCHEDULE_RETRY_INTERVAL)
