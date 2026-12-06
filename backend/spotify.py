"""Spotify Connect support (go-librespot).

A small client for go-librespot's local API: an events WebSocket
(/events, JSON text frames {"type": ..., "data": {...}}) and a few HTTP
control calls. No FastAPI here; backend/app.py wires it up. See
docs/superpowers/specs/2026-12-06-spotify-receiver-design.md.
"""

import asyncio
import json
import logging
import urllib.request
from typing import Awaitable, Callable, Optional

from websockets.asyncio.client import connect

log = logging.getLogger(__name__)


async def _noop_event(type_: str, data: dict) -> None:
    return None


def _http(method: str, url: str, body: Optional[dict], timeout: float):
    """(status, parsed JSON or None); raises on network errors/non-2xx."""
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        status = resp.status
    if status == 200 and raw:
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, None
    return status, None


class SpotifyClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:3678",
        on_event: Callable[[str, dict], Awaitable[None]] = _noop_event,
        on_connect: Optional[Callable[[], Awaitable[None]]] = None,
        on_disconnect: Optional[Callable[[], Awaitable[None]]] = None,
        retry: float = 3.0,
        timeout: float = 1.5,
    ):
        self.base_url = base_url.rstrip("/")
        self.ws_url = (
            "ws" + self.base_url[len("http"):] + "/events"
            if self.base_url.startswith("http")
            else self.base_url + "/events"
        )
        self.on_event = on_event
        self.on_connect = on_connect
        # Called when an established events connection ends (go-librespot
        # stopped or crashed), not when a connection attempt fails.
        self.on_disconnect = on_disconnect
        self.retry = retry
        self.timeout = timeout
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

    async def _run(self) -> None:
        while True:
            connected = False
            try:
                async with connect(self.ws_url, open_timeout=self.timeout) as ws:
                    connected = True
                    if self.on_connect is not None:
                        try:
                            await self.on_connect()
                        except Exception:
                            log.exception("spotify on_connect failed")
                    async for frame in ws:
                        await self._dispatch(frame)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.debug("spotify events connection: %s", e)
            if connected and self.on_disconnect is not None:
                try:
                    await self.on_disconnect()
                except Exception:
                    log.exception("spotify on_disconnect failed")
            await asyncio.sleep(self.retry)

    async def _dispatch(self, frame) -> None:
        if not isinstance(frame, str):
            return
        try:
            msg = json.loads(frame)
            type_ = msg["type"]
            data = msg.get("data") or {}
        except (ValueError, KeyError, TypeError, AttributeError):
            log.debug("spotify: bad event frame skipped")
            return
        try:
            await self.on_event(type_, data)
        except Exception:
            log.exception("spotify event handler failed (%s)", type_)

    async def _call(self, method: str, path: str, body: Optional[dict] = None):
        """(status, json) or None on any failure."""
        try:
            return await asyncio.to_thread(
                _http, method, self.base_url + path, body, self.timeout
            )
        except Exception as e:
            log.debug("spotify %s %s failed: %s", method, path, e)
            return None

    async def status(self) -> Optional[dict]:
        res = await self._call("GET", "/status")
        if res is None or res[0] != 200 or not isinstance(res[1], dict):
            return None
        return res[1]

    async def has_session(self) -> bool:
        return await self.status() is not None

    async def _post(self, path: str, body: Optional[dict] = None) -> bool:
        res = await self._call("POST", path, body)
        return res is not None and 200 <= res[0] < 300

    async def pause(self) -> bool:
        return await self._post("/player/pause")

    async def stop(self) -> bool:
        return await self._post("/player/stop")

    async def play(self, uri: str, skip_to_uri: Optional[str] = None) -> bool:
        body = {"uri": uri}
        if skip_to_uri is not None:
            body["skip_to_uri"] = skip_to_uri
        return await self._post("/player/play", body)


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
