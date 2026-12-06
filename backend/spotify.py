"""Spotify Connect support (Spotify Soloist).

A small client for Soloist's local WebSocket API: it receives JSON events
({"type": ..., ...}) and sends JSON commands ({"type": "command",
"command": NAME, ...}), each answered by a "command_result" or "error".
No FastAPI here; backend/app.py wires it up. See
docs/superpowers/specs/2026-12-06-spotify-soloist-design.md.
"""

import asyncio
import json
import logging
import urllib.request
from collections import deque
from typing import Awaitable, Callable, Deque, Dict, Optional

from websockets.asyncio.client import connect

log = logging.getLogger(__name__)


async def _noop_event(type_: str, msg: dict) -> None:
    return None


class SpotifyClient:
    def __init__(
        self,
        url: str = "ws://127.0.0.1:3678",
        on_event: Callable[[str, dict], Awaitable[None]] = _noop_event,
        on_connect: Optional[Callable[[], Awaitable[None]]] = None,
        on_disconnect: Optional[Callable[[], Awaitable[None]]] = None,
        retry: float = 3.0,
        timeout: float = 1.5,
    ):
        self.url = url
        self.on_event = on_event
        self.on_connect = on_connect
        # Called when an established connection ends (Soloist stopped or
        # crashed), not when a connection attempt fails.
        self.on_disconnect = on_disconnect
        self.retry = retry
        self.timeout = timeout
        # Whether Soloist is the active Spotify Connect device, and its
        # playback status (idle|playing|paused|buffering). Cleared while
        # disconnected.
        self.active = False
        self.status = ""
        self._ws = None
        self._pending: Dict[str, Deque[asyncio.Future]] = {}
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        # The cancel may land after a connection ended (while its last
        # events are delivered), past _run's own cleanup.
        self._fail_commands()
        self._clear_state()

    async def _run(self) -> None:
        while True:
            connected = False
            events: asyncio.Queue = asyncio.Queue()
            delivery: Optional[asyncio.Task] = None
            try:
                async with connect(self.url, open_timeout=self.timeout) as ws:
                    connected = True
                    self._ws = ws
                    if self.on_connect is not None:
                        try:
                            await self.on_connect()
                        except Exception:
                            log.exception("spotify on_connect failed")
                    # Events go to on_event from a task of their own, so
                    # this loop keeps reading while a handler runs: a
                    # handler that awaits a command still gets its
                    # command_result.
                    delivery = asyncio.create_task(self._deliver(events))
                    async for frame in ws:
                        self._dispatch(frame, events)
            except asyncio.CancelledError:
                if delivery is not None:
                    delivery.cancel()
                    try:
                        await delivery
                    except asyncio.CancelledError:
                        pass
                self._fail_commands()
                self._clear_state()
                raise
            except Exception as e:
                log.debug("spotify connection: %s", e)
            # Nothing more will be read: fail what's still waiting, then
            # hand over the events already received before on_disconnect.
            self._fail_commands()
            if delivery is not None:
                events.put_nowait(None)
                await delivery
            self._clear_state()
            if connected and self.on_disconnect is not None:
                try:
                    await self.on_disconnect()
                except Exception:
                    log.exception("spotify on_disconnect failed")
            await asyncio.sleep(self.retry)

    def _fail_commands(self) -> None:
        self._ws = None
        for waiters in self._pending.values():
            for fut in waiters:
                if not fut.done():
                    fut.set_result(False)
        self._pending.clear()

    def _clear_state(self) -> None:
        self.active = False
        self.status = ""

    async def _deliver(self, events: asyncio.Queue) -> None:
        """Hand events to on_event one at a time, in order, until the
        None that marks the end of the connection."""
        while True:
            item = await events.get()
            if item is None:
                return
            type_, msg = item
            try:
                await self.on_event(type_, msg)
            except Exception:
                log.exception("spotify event handler failed (%s)", type_)

    def _dispatch(self, frame, events: asyncio.Queue) -> None:
        if not isinstance(frame, str):
            return
        try:
            msg = json.loads(frame)
            type_ = msg["type"]
        except (ValueError, KeyError, TypeError):
            log.debug("spotify: bad frame skipped")
            return
        if "is_active" in msg and type_ in (
            "auth_state", "device_changed", "playback_state"
        ):
            self.active = bool(msg["is_active"])
        if type_ in ("playback_state", "playback_changed") and isinstance(
            msg.get("status"), str
        ):
            self.status = msg["status"]
        if type_ in ("command_result", "error"):
            waiters = self._pending.get(msg.get("command"))
            while waiters:
                fut = waiters.popleft()
                if not fut.done():
                    fut.set_result(type_ == "command_result")
                    break
        events.put_nowait((type_, msg))

    async def command(self, name: str, **args) -> bool:
        """True once Soloist confirms `name`; False on error, timeout or
        when not connected."""
        ws = self._ws
        if ws is None:
            return False
        fut = asyncio.get_running_loop().create_future()
        waiters = self._pending.setdefault(name, deque())
        waiters.append(fut)
        try:
            await ws.send(
                json.dumps({"type": "command", "command": name, **args})
            )
            return await asyncio.wait_for(fut, self.timeout)
        except Exception as e:
            log.debug("spotify command %s failed: %r", name, e)
            return False
        finally:
            try:
                waiters.remove(fut)
            except ValueError:
                pass

    async def play(self) -> bool:
        return await self.command("play")

    async def pause(self) -> bool:
        return await self.command("pause")

    async def deactivate(self) -> bool:
        return await self.command("deactivate")

    async def set_volume(self, volume: int) -> bool:
        return await self.command("set_volume", volume=volume)


def _fetch(url: str, timeout: float, limit: int) -> Optional[bytes]:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        data = resp.read(limit + 1)
    return data if len(data) <= limit else None


async def fetch_bytes(
    url: str, timeout: float = 3.0, limit: int = 5_000_000
) -> Optional[bytes]:
    """Download cover art. None on any failure, a non-http(s) URL, or if
    it exceeds `limit`."""
    if not url.startswith(("http://", "https://")):
        return None
    try:
        return await asyncio.to_thread(_fetch, url, timeout, limit)
    except Exception as e:
        log.debug("fetch %s failed: %s", url, e)
        return None
