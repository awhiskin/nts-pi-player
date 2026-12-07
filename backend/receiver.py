"""AirPlay receiver support (shairport-sync).

The pure pieces the backend needs to share the DAC with shairport-sync:
whether the DAC is free (read from the kernel), asking shairport-sync to
drop its session, and reading its metadata pipe. No FastAPI here;
backend/app.py wires it up. See
docs/superpowers/specs/2026-12-06-airplay-receiver-design.md.
"""

import asyncio
import base64
import binascii
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional

log = logging.getLogger(__name__)

PROC_ASOUND = Path("/proc/asound")

_CARD_RE = re.compile(r"CARD=([^,\s]+)")
_OWNER_RE = re.compile(r"owner_pid\s*:\s*(\d+)")


def dac_card(device: Optional[str]) -> Optional[str]:
    """The ALSA card id in an mpv/ALSA device string, e.g.
    "alsa/plughw:CARD=Pro,DEV=0" -> "Pro". None when there isn't one."""
    if not device:
        return None
    m = _CARD_RE.search(device)
    return m.group(1) if m else None


def dac_status(
    card: Optional[str], proc_root: Path = PROC_ASOUND
) -> tuple[str, Optional[int]]:
    """Who has the DAC's playback device open, from the kernel's view.

    ("free", None) when nobody has it open, ("busy", owner_pid) when
    someone does, ("unknown", None) when we can't tell (not a Pi, no card).
    """
    if not card:
        return ("unknown", None)
    try:
        text = (proc_root / card / "pcm0p" / "sub0" / "status").read_text()
    except OSError:
        return ("unknown", None)
    if text.strip().startswith("closed"):
        return ("free", None)
    m = _OWNER_RE.search(text)
    return ("busy", int(m.group(1)) if m else None)


def dac_owner_name(
    card: Optional[str],
    proc_root: Path = PROC_ASOUND,
    proc: Path = Path("/proc"),
) -> Optional[str]:
    """Process name (comm) of whoever has the DAC open, or None when it's
    free, unknown or the owner has gone. The kernel reports the owning
    thread; the name comes from its thread-group leader, since threads
    can carry their own names."""
    status, pid = dac_status(card, proc_root=proc_root)
    if status != "busy" or pid is None:
        return None
    tgid = pid
    try:
        for line in (proc / str(pid) / "status").read_text().splitlines():
            if line.startswith("Tgid:"):
                tgid = int(line.split()[1])
                break
    except (OSError, ValueError, IndexError):
        pass
    try:
        return (proc / str(tgid) / "comm").read_text().strip() or None
    except OSError:
        return None


async def wait_dac_free(
    card: Optional[str],
    timeout: float = 1.5,
    interval: float = 0.05,
    proc_root: Path = PROC_ASOUND,
    allow: frozenset[str] = frozenset(),
    proc: Path = Path("/proc"),
) -> bool:
    """Wait until the DAC is free. True when free (or unknowable), or when
    its owner is one of the `allow` process names (a receiver we're happy
    to share with); False if still held by someone else after `timeout`."""
    deadline = time.monotonic() + timeout
    while True:
        status, _ = dac_status(card, proc_root=proc_root)
        if status != "busy":
            return True
        owner = dac_owner_name(card, proc_root=proc_root, proc=proc)
        if owner is not None and owner in allow:
            return True
        if time.monotonic() >= deadline:
            log.warning("DAC %s still busy (owner %s) after %.1fs", card, owner, timeout)
            return False
        await asyncio.sleep(interval)


# --- dropping an AirPlay session ---------------------------------------------

_DROP_SESSION_CMD = (
    "busctl", "call", "org.gnome.ShairportSync", "/org/gnome/ShairportSync",
    "org.gnome.ShairportSync", "DropSession",
)


async def drop_airplay_session(timeout: float = 3.0) -> bool:
    """Ask shairport-sync (system D-Bus) to end its current session, so it
    lets go of the DAC. Best-effort: False on any failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *_DROP_SESSION_CMD,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        log.warning("can't drop AirPlay session: %s", exc)
        return False
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        log.warning("dropping the AirPlay session timed out after %.1fs", timeout)
        return False
    if proc.returncode != 0:
        log.warning("dropping the AirPlay session failed: %s", (err or b"").decode(errors="replace").strip())
        return False
    return True

# --- metadata pipe ---------------------------------------------------------
# shairport-sync's metadata pipe carries items like (metadata/pipe.c):
#   <item><type>636f7265</type><code>6d696e6d</code><length>4</length>
#   <data encoding="base64">U29uZw==</data></item>
# type/code are four-char codes in hex; <data> only when length > 0.

_ITEM_RE = re.compile(
    rb"<item><type>([0-9a-fA-F]{8})</type><code>([0-9a-fA-F]{8})</code>"
    rb"<length>(\d+)</length>"
    rb"(?:\s*<data encoding=\"base64\">\s*(.*?)</data>)?\s*</item>",
    re.S,
)
_MAX_BUFFER = 8 * 1024 * 1024  # well above any cover art


class MetadataParser:
    """Turns chunks read from the pipe into (type, code, payload) items.
    Items can be split across reads, so the unparsed tail is kept."""

    def __init__(self) -> None:
        self._buf = b""

    def feed(self, data: bytes) -> list[tuple[str, str, bytes]]:
        self._buf += data
        items: list[tuple[str, str, bytes]] = []
        end = 0
        for m in _ITEM_RE.finditer(self._buf):
            end = m.end()
            try:
                t = bytes.fromhex(m.group(1).decode()).decode("ascii")
                c = bytes.fromhex(m.group(2).decode()).decode("ascii")
                payload = base64.b64decode(m.group(4) or b"")
            except (ValueError, UnicodeDecodeError, binascii.Error):
                log.warning("skipping malformed metadata item")
                continue
            items.append((t, c, payload))
        self._buf = self._buf[end:]
        if len(self._buf) > _MAX_BUFFER:
            log.warning("metadata buffer overflow, dropping %d bytes", len(self._buf))
            self._buf = b""
        return items


_TRACK_FIELDS = {"minm": "title", "asar": "artist", "asal": "album"}


@dataclass
class TrackInfo:
    """What one source says it's playing."""

    client: str = ""
    title: str = ""
    artist: str = ""
    album: str = ""
    art: Optional[bytes] = None
    art_type: str = ""
    art_version: int = 0
    uri: str = ""  # Spotify only
    # Spotify only: the biggest cover's CDN URL, for browsers to load
    # straight from Spotify (the Pi screen makes do with `art`).
    art_hd: str = ""


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _list(v) -> list:
    return v if isinstance(v, list) else []


def _name(entity) -> str:
    """identity.name of a Soloist entity (an item, artist or album)."""
    deco = _dict(_dict(entity).get("decorations"))
    return str(_dict(deco.get("identity")).get("name") or "")


class ReceiverState:
    """Who's in charge of the DAC (None = NTS, else a receiver source:
    "airplay" or "spotify") plus what each source has told us about its
    current track. `generation` is for the app to tell stale events apart."""

    def __init__(self) -> None:
        self.source: Optional[str] = None
        self.generation = 0
        self.tracks: dict[str, TrackInfo] = {
            "airplay": TrackInfo(),
            "spotify": TrackInfo(),
        }
        # Spotify's volume (0-100) as the app last knew it; None = unknown.
        self.spotify_volume: Optional[int] = None
        self._in_bundle = False

    def display(self) -> TrackInfo:
        return self.tracks[self.source] if self.source else TrackInfo()

    def message(self) -> dict:
        t = self.display()
        return {
            "type": "receiver",
            "source": self.source,
            "client": t.client,
            "title": t.title,
            "artist": t.artist,
            "album": t.album,
            "artwork": f"/receiver/artwork?v={self.source}-{t.art_version}" if t.art else None,
            "artwork_hd": t.art_hd or None,
            # Spotify only: the knob controls it, so the screen shows it.
            "volume": self.spotify_volume if self.source == "spotify" else None,
        }

    def clear(self, source: str) -> None:
        """Forget a source's track. art_version keeps counting up so an
        artwork URL is never reused for different art."""
        old = self.tracks[source]
        fresh = TrackInfo()
        fresh.art_version = old.art_version + 1 if old.art else old.art_version
        self.tracks[source] = fresh
        if source == "spotify":
            self.spotify_volume = None

    def set_art(self, source: str, data: Optional[bytes]) -> None:
        t = self.tracks[source]
        if data:
            t.art = data
            t.art_type = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
            t.art_version += 1
        else:
            t.art = None
            t.art_type = ""

    def set_spotify_item(self, item: dict) -> Optional[str]:
        """Fill the Spotify buffer from a Soloist `item` (every field
        replaced). Returns its cover URL, or None: the 640 px "large"
        size, which fills the screen without the decode cost of
        "xlarge" (up to ~2000 px), else the ~300 px "default", else
        whatever there is."""
        deco = _dict(item.get("decorations"))
        t = self.tracks["spotify"]
        t.title = _name(item)
        t.artist = ", ".join(
            n for n in (_name(_dict(c).get("entity")) for c in _list(deco.get("creators"))) if n
        )
        t.album = _name(_dict(deco.get("parent")).get("entity"))
        t.uri = str(item.get("uri") or "")
        covers = [
            c for c in _list(_dict(deco.get("visual_identity")).get("cover"))
            if isinstance(c, dict) and c.get("url")
        ]
        t.art_hd = next(
            (str(c["url"]) for c in covers
             if c.get("size") == "xlarge" and str(c["url"]).startswith(("http://", "https://"))),
            "",
        )
        for size in ("large", "default"):
            for c in covers:
                if c.get("size") == size:
                    return str(c["url"])
        return str(covers[0]["url"]) if covers else None

    def handle_item(self, type_: str, code: str, data: bytes) -> Optional[str]:
        """Apply one AirPlay metadata item. Returns "resume", "pause",
        "changed" (worth re-broadcasting) or None."""
        t = self.tracks["airplay"]
        if type_ == "ssnc":
            if code in ("pbeg", "pres", "prsm"):
                # pres is AirPlay 2's resume; prsm is deprecated but still
                # sent in some cases. A lost mden mustn't leave us in a
                # bundle forever, so play begin closes one.
                if code == "pbeg":
                    self._in_bundle = False
                return "resume"
            if code == "paus":
                return "pause"
            if code == "mdst":
                self._in_bundle = True
                return None
            if code == "mden":
                self._in_bundle = False
                return "changed"
            if code == "snam":
                name = data.decode("utf-8", errors="replace")
                if t.client and name != t.client:
                    self.clear("airplay")
                    t = self.tracks["airplay"]
                t.client = name
                return "changed"
            if code == "PICT":
                self.set_art("airplay", data)
                return None if self._in_bundle else "changed"
            return None
        if type_ == "core" and code in _TRACK_FIELDS:
            setattr(t, _TRACK_FIELDS[code], data.decode("utf-8", errors="replace"))
            return None if self._in_bundle else "changed"
        return None


OnItem = Callable[[str, str, bytes], Awaitable[None]]


class MetadataReader:
    """Reads shairport-sync's metadata FIFO.

    Reads happen on a daemon thread with blocking reads, handing chunks to
    the event loop, because uvloop (which uvicorn uses) can't watch a FIFO
    with add_reader on every platform. Besides the read end (owned by the
    thread) we hold a write end of our own (owned by the event loop):
    while we hold it the thread never sees EOF when shairport-sync closes
    its end, so shairport-sync (which opens its end non-blocking and drops
    metadata when nobody's reading) always finds a reader. Closing time
    uses it too: a write wakes the blocked read so the thread can exit.

    If the FIFO doesn't exist yet (shairport-sync not installed or not
    started), it retries every `retry` seconds; not on a Pi it just never
    finds it.
    """

    def __init__(self, path: str, on_item: OnItem, retry: float = 3.0) -> None:
        self._path = path
        self._on_item = on_item
        self._retry = retry
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while True:
            try:
                rfd = os.open(self._path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                await asyncio.sleep(self._retry)
                continue
            try:
                wfd = os.open(self._path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                os.close(rfd)
                await asyncio.sleep(self._retry)
                continue
            os.set_blocking(rfd, True)
            try:
                await self._consume(rfd, wfd)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("metadata pipe reader failed; retrying")
            await asyncio.sleep(self._retry)

    async def _consume(self, rfd: int, wfd: int) -> None:
        loop = asyncio.get_running_loop()
        chunks: asyncio.Queue = asyncio.Queue()
        stopping = threading.Event()

        def read_loop() -> None:
            try:
                while not stopping.is_set():
                    data = os.read(rfd, 65536)
                    if stopping.is_set():
                        break
                    loop.call_soon_threadsafe(chunks.put_nowait, data)
                    if not data:
                        break
            except OSError as exc:
                if not stopping.is_set():
                    try:
                        loop.call_soon_threadsafe(chunks.put_nowait, exc)
                    except RuntimeError:
                        pass  # loop already closed (shutdown)
            except RuntimeError:
                pass  # loop closed under us (shutdown)
            finally:
                os.close(rfd)

        thread = threading.Thread(target=read_loop, name="airplay-metadata", daemon=True)
        thread.start()
        parser = MetadataParser()
        try:
            while True:
                data = await chunks.get()
                if isinstance(data, OSError):
                    log.warning("metadata pipe read failed: %s", data)
                    return
                if not data:
                    return
                for type_, code, payload in parser.feed(data):
                    try:
                        await self._on_item(type_, code, payload)
                    except Exception:
                        log.exception("metadata handler failed on %s/%s", type_, code)
        finally:
            # Wake the blocked read (we hold a write end) so the thread
            # exits and closes the FIFO.
            stopping.set()
            try:
                os.write(wfd, b"\n")
            except OSError:
                pass
            os.close(wfd)
