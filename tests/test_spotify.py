import asyncio
import json
import socket
import time
import unittest
from contextlib import asynccontextmanager

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from backend import spotify


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def wait_for(cond, tries=150):
    for _ in range(tries):
        if cond():
            return True
        await asyncio.sleep(0.02)
    return cond()


class SoloistTestCase(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def running(self, handler, **kwargs):
        """Serve `handler`, run a client against it, clean up both."""
        self.events = []

        async def on_event(t, m):
            self.events.append((t, m))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = spotify.SpotifyClient(
                f"ws://127.0.0.1:{port}", on_event=on_event, **kwargs
            )
            client.start()
            try:
                yield client
            finally:
                await client.close()

    def sending(self, *msgs, hold=True):
        async def handler(ws):
            for m in msgs:
                await ws.send(json.dumps(m))
            if hold:
                await ws.wait_closed()

        return handler


class EventTests(SoloistTestCase):
    async def test_events_forwarded_and_state_tracked(self):
        auth = {"type": "auth_state", "logged_in": True, "is_active": True,
                "device_name": "Pi Speakers"}
        state = {"type": "playback_state", "status": "playing", "volume": 50,
                 "is_active": True}
        async with self.running(self.sending(auth, state)) as client:
            await wait_for(lambda: len(self.events) >= 2)
            self.assertEqual(self.events, [("auth_state", auth), ("playback_state", state)])
            self.assertIs(client.active, True)
            self.assertEqual(client.status, "playing")

    async def test_device_changed_inactive_clears_active(self):
        async with self.running(self.sending(
            {"type": "auth_state", "logged_in": True, "is_active": True},
            {"type": "device_changed", "is_active": False, "device_name": "x"},
        )) as client:
            await wait_for(lambda: len(self.events) >= 2)
            self.assertIs(client.active, False)

    async def test_playback_changed_updates_status(self):
        async with self.running(self.sending(
            {"type": "playback_state", "status": "paused", "is_active": True},
            {"type": "playback_changed", "status": "playing"},
        )) as client:
            await wait_for(lambda: len(self.events) >= 2)
            self.assertEqual(client.status, "playing")
            self.assertIs(client.active, True)

    async def test_bad_frames_skipped(self):
        async def handler(ws):
            await ws.send("not json")
            await ws.send('[1]')
            await ws.send('{"nope":1}')
            await ws.send('{"type":"volume_changed","volume":44}')
            await ws.wait_closed()

        async with self.running(handler):
            await wait_for(lambda: self.events)
            self.assertEqual(self.events, [("volume_changed", {"type": "volume_changed", "volume": 44})])

    async def test_handler_exception_is_logged_not_fatal(self):
        async def handler(ws):
            await ws.send('{"type":"a"}')
            await ws.send('{"type":"b"}')
            await ws.wait_closed()

        seen = []

        async def on_event(t, m):
            seen.append(t)
            raise RuntimeError("boom")

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = spotify.SpotifyClient(f"ws://127.0.0.1:{port}", on_event=on_event)
            client.start()
            try:
                with self.assertLogs("backend.spotify", "ERROR"):
                    await wait_for(lambda: len(seen) >= 2)
            finally:
                await client.close()
        self.assertEqual(seen, ["a", "b"])


class CommandTests(SoloistTestCase):
    def replying(self, reply_for):
        self.received = []

        async def handler(ws):
            try:
                async for frame in ws:
                    msg = json.loads(frame)
                    self.received.append(msg)
                    reply = reply_for(msg)
                    if reply is not None:
                        await ws.send(json.dumps(reply))
            except ConnectionClosed:
                pass

        return handler

    async def test_command_round_trip(self):
        h = self.replying(lambda m: {"type": "command_result", "command": m["command"]})
        async with self.running(h) as client:
            await wait_for(lambda: client._ws is not None)
            self.assertTrue(await client.deactivate())
            self.assertEqual(self.received, [{"type": "command", "command": "deactivate"}])
            # command_result is still forwarded (delivered after the
            # command has resolved)
            await wait_for(lambda: self.events)
            self.assertEqual(self.events[-1][0], "command_result")

    async def test_pause(self):
        h = self.replying(lambda m: {"type": "command_result", "command": m["command"]})
        async with self.running(h) as client:
            await wait_for(lambda: client._ws is not None)
            self.assertTrue(await client.pause())
            self.assertEqual(self.received[0]["command"], "pause")

    async def test_play_sends_play(self):
        h = self.replying(lambda m: {"type": "command_result", "command": m["command"]})
        async with self.running(h) as client:
            await wait_for(lambda: client._ws is not None)
            self.assertTrue(await client.play())
            self.assertEqual(self.received, [{"type": "command", "command": "play"}])

    async def test_set_volume_sends_volume(self):
        h = self.replying(lambda m: {"type": "command_result", "command": m["command"]})
        async with self.running(h) as client:
            await wait_for(lambda: client._ws is not None)
            self.assertTrue(await client.set_volume(25))
            self.assertEqual(
                self.received, [{"type": "command", "command": "set_volume", "volume": 25}]
            )

    async def test_command_error_returns_false(self):
        h = self.replying(
            lambda m: {"type": "error", "command": m["command"], "message": "x"}
        )
        async with self.running(h) as client:
            await wait_for(lambda: client._ws is not None)
            self.assertFalse(await client.pause())
            await wait_for(lambda: self.events)
            self.assertEqual(self.events[-1][0], "error")

    async def test_command_timeout_returns_false(self):
        h = self.replying(lambda m: None)
        async with self.running(h, timeout=0.1) as client:
            await wait_for(lambda: client._ws is not None)
            self.assertFalse(await client.pause())

    async def test_concurrent_same_name_resolve_in_order(self):
        async def handler(ws):
            frames = [await ws.recv(), await ws.recv()]
            # first gets an error, second a result
            await ws.send('{"type":"error","command":"pause","message":"x"}')
            await ws.send('{"type":"command_result","command":"pause"}')
            await ws.wait_closed()

        async with self.running(handler) as client:
            await wait_for(lambda: client._ws is not None)
            first = asyncio.create_task(client.pause())
            await asyncio.sleep(0.02)
            second = asyncio.create_task(client.pause())
            self.assertEqual(await first, False)
            self.assertEqual(await second, True)


    async def test_command_awaited_from_event_handler_resolves_promptly(self):
        # The app sets the starting volume from inside on_event: the
        # reader must still read the command_result meanwhile.
        received = []

        async def handler(ws):
            await ws.send('{"type":"playback_changed","status":"playing"}')
            try:
                async for frame in ws:
                    msg = json.loads(frame)
                    received.append(msg)
                    await ws.send(json.dumps({"type": "command_result", "command": msg["command"]}))
            except ConnectionClosed:
                pass

        results = []
        later = []

        async def on_event(t, m):
            if t == "playback_changed":
                start = time.monotonic()
                results.append((await client.set_volume(25), time.monotonic() - start))
            else:
                later.append(t)

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = spotify.SpotifyClient(
                f"ws://127.0.0.1:{port}", on_event=on_event, timeout=1.5
            )
            client.start()
            try:
                await wait_for(lambda: results and later)
            finally:
                await client.close()
        self.assertEqual(len(results), 1)
        ok, elapsed = results[0]
        self.assertTrue(ok)
        self.assertLess(elapsed, 0.5)
        # The command_result is still delivered, after the event that
        # was being handled.
        self.assertEqual(later, ["command_result"])

    async def test_events_delivered_in_order_and_before_disconnect(self):
        order = []

        async def handler(ws):
            for i in range(5):
                await ws.send(json.dumps({"type": "e", "i": i}))
            await ws.close()

        async def on_event(t, m):
            await asyncio.sleep(0.01)  # slower than the reader
            order.append(m["i"])

        async def on_disconnect():
            order.append("disconnect")

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = spotify.SpotifyClient(
                f"ws://127.0.0.1:{port}", on_event=on_event,
                on_disconnect=on_disconnect, retry=5,
            )
            client.start()
            try:
                await wait_for(lambda: "disconnect" in order)
            finally:
                await client.close()
        self.assertEqual(order, [0, 1, 2, 3, 4, "disconnect"])

    async def test_close_while_handler_runs_leaves_no_task(self):
        started = asyncio.Event()

        async def handler(ws):
            await ws.send('{"type":"slow"}')
            await ws.wait_closed()

        async def on_event(t, m):
            started.set()
            await asyncio.sleep(10)

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            before = set(asyncio.all_tasks())
            client = spotify.SpotifyClient(f"ws://127.0.0.1:{port}", on_event=on_event)
            client.start()
            await asyncio.wait_for(started.wait(), 2)
            await client.close()
            await asyncio.sleep(0)
            leftover = [
                t for t in set(asyncio.all_tasks()) - before
                if not t.done()
                and t.get_coro().cr_code.co_filename == spotify.__file__
            ]
            self.assertEqual(leftover, [])


class ConnectionTests(SoloistTestCase):
    async def test_reconnect_calls_on_connect_again_and_disconnect(self):
        connects = 0
        disconnects = 0

        async def handler(ws):
            await ws.send('{"type":"auth_state","logged_in":true,"is_active":true}')
            await ws.close()

        async def on_connect():
            nonlocal connects
            connects += 1

        async def on_disconnect():
            nonlocal disconnects
            disconnects += 1

        async with self.running(
            handler, on_connect=on_connect, on_disconnect=on_disconnect, retry=0.05
        ) as client:
            await wait_for(lambda: connects >= 2)
            self.assertGreaterEqual(connects, 2)
            self.assertGreaterEqual(disconnects, 1)
            self.assertLessEqual(disconnects, connects)
        self.assertIs(client.active, False)
        self.assertEqual(client.status, "")

    async def test_disconnect_clears_state(self):
        async def handler(ws):
            await ws.send('{"type":"playback_state","status":"playing","is_active":true}')
            await asyncio.sleep(0.1)
            await ws.close()

        async with self.running(handler, retry=5) as client:
            await wait_for(lambda: client.active)
            self.assertTrue(client.active)
            await wait_for(lambda: not client.active)
            self.assertIs(client.active, False)
            self.assertEqual(client.status, "")

    async def test_no_server_is_quiet(self):
        client = spotify.SpotifyClient(
            f"ws://127.0.0.1:{closed_port()}", retry=0.05, timeout=0.1
        )
        client.start()
        try:
            await asyncio.sleep(0.15)
            t0 = time.monotonic()
            self.assertFalse(await client.command("pause"))
            self.assertLess(time.monotonic() - t0, 0.2)
            self.assertIs(client.active, False)
        finally:
            await client.close()


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_failure_returns_none(self):
        self.assertIsNone(
            await spotify.fetch_bytes(f"http://127.0.0.1:{closed_port()}/x")
        )

    async def test_fetch_bytes_rejects_non_http_schemes(self):
        self.assertIsNone(await spotify.fetch_bytes("file:///etc/hosts"))


if __name__ == "__main__":
    unittest.main()
