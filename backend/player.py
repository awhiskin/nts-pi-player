import asyncio
import json
import logging
import os
import re
import subprocess
from typing import Any, Awaitable, Callable, Optional

SOCKET_PATH = "/tmp/nts-pi-player-mpv.sock"

# Stable IDs for observed properties — id is echoed back in property-change events.
PROP_IDS = {
    "time-pos": 1,
    "duration": 2,
    "pause": 3,
}

EventCallback = Callable[[dict], Awaitable[None]]

log = logging.getLogger(__name__)

ASOUND_CARDS = "/proc/asound/cards"
# The Pi's built-in outputs. Any other card (a DAC HAT such as the
# Raspberry Pi DAC Pro, or a USB DAC) is assumed to be the one you want.
ONBOARD_CARD = "Headphones"
_BUILTIN_CARD = re.compile(r"^(Headphones|vc4hdmi\d*|HDMI\d*|b1|b2)$", re.IGNORECASE)


def _alsa_card_ids() -> list[str]:
    """Card ids in /proc/asound/cards order, e.g. ["Headphones", "vc4hdmi0", "Pro"]."""
    try:
        with open(ASOUND_CARDS) as f:
            text = f.read()
    except OSError:
        return []
    return re.findall(r"^\s*\d+\s+\[(\S+)\s*\]", text, re.MULTILINE)


def pick_audio_device() -> Optional[str]:
    """mpv --audio-device to use.

    Names the card rather than relying on ALSA's default, which on the Pi
    is pinned by card *number* (~/.asoundrc) and the numbering isn't
    stable across boots. Order of preference:
      1. NTS_AUDIO_DEVICE, if set (any mpv device string; "auto" = mpv's own choice)
      2. an add-on DAC (HAT / USB), if one is present
      3. the onboard 3.5mm jack
      4. mpv's default (not a Pi, e.g. a dev laptop)
    Chosen once when mpv starts; a HAT can't be hot-plugged anyway.
    """
    override = os.getenv("NTS_AUDIO_DEVICE", "").strip()
    if override:
        return None if override == "auto" else override
    cards = _alsa_card_ids()
    for card in cards:
        if not _BUILTIN_CARD.match(card):
            return f"alsa/plughw:CARD={card},DEV=0"
    if ONBOARD_CARD in cards:
        return f"alsa/plughw:CARD={ONBOARD_CARD},DEV=0"
    return None


class Player:
    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._next_request_id = 100  # property-change ids reserved < 100
        self._pending: dict[int, asyncio.Future] = {}
        self._on_event: Optional[EventCallback] = None

    async def start(self, on_event: EventCallback) -> None:
        self._on_event = on_event
        try:
            os.unlink(SOCKET_PATH)
        except FileNotFoundError:
            pass
        args = [
            "mpv",
            "--idle",
            "--no-video",
            # Warnings and errors (stream drops, reconnects, decoder and
            # ALSA trouble) go to stderr, which reaches the journal.
            "--quiet",
            "--msg-level=all=warn",
            f"--input-ipc-server={SOCKET_PATH}",
        ]
        device = pick_audio_device()
        if device:
            args.append(f"--audio-device={device}")
        log.warning("mpv audio device: %s", device or "mpv default")
        self._proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )
        # Wait for socket to be ready (mpv creates it asynchronously)
        for _ in range(50):
            if os.path.exists(SOCKET_PATH):
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("mpv IPC socket did not appear")

        self._reader, self._writer = await asyncio.open_unix_connection(SOCKET_PATH)
        self._reader_task = asyncio.create_task(self._read_loop())

        for name, pid in PROP_IDS.items():
            await self._send("observe_property", pid, name)

    async def shutdown(self) -> None:
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
        if self._reader_task is not None:
            self._reader_task.cancel()
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        try:
            os.unlink(SOCKET_PATH)
        except FileNotFoundError:
            pass

    @property
    def pid(self) -> Optional[int]:
        """mpv's process id while it's running. Lets the backend tell "mpv
        has the DAC open" from "something else (AirPlay) has it"."""
        if self._proc is not None and self._proc.poll() is None:
            return self._proc.pid
        return None

    async def play(self, url: str) -> None:
        await self._send("loadfile", url)
        await self._send("set_property", "pause", False)

    async def pause(self) -> None:
        await self._send("set_property", "pause", True)

    async def resume(self) -> None:
        await self._send("set_property", "pause", False)

    async def stop(self) -> None:
        await self._send("stop")

    async def seek(self, position: float) -> dict:
        """Jump to `position` seconds from the start. Returns mpv's reply:
        {"error": "success"} when the seek was accepted."""
        return await self._send("seek", float(position), "absolute+exact")

    async def set_volume(self, value: int) -> None:
        await self._send("set_property", "volume", int(value))

    async def _send(self, *command: Any) -> dict:
        if self._writer is None:
            return {"error": "not_started"}
        rid = self._next_request_id
        self._next_request_id += 1
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        payload = json.dumps({"command": list(command), "request_id": rid}) + "\n"
        try:
            self._writer.write(payload.encode())
            await self._writer.drain()
        except Exception as exc:
            self._pending.pop(rid, None)
            return {"error": f"write_failed: {exc}"}
        try:
            return await asyncio.wait_for(fut, timeout=5)
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            return {"error": "timeout"}

    async def _read_loop(self) -> None:
        assert self._reader is not None
        while True:
            try:
                line = await self._reader.readline()
            except Exception:
                return
            if not line:
                return
            try:
                msg = json.loads(line.decode())
            except json.JSONDecodeError:
                continue
            if "request_id" in msg:
                fut = self._pending.pop(msg["request_id"], None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
            elif "event" in msg and self._on_event is not None:
                try:
                    await self._on_event(msg)
                except Exception:
                    pass
