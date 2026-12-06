import asyncio
import json
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from websockets.asyncio.server import serve

from backend import spotify


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class EventTests(unittest.IsolatedAsyncioTestCase):
    async def test_events_and_reconnect(self):
        events = []
        connects = 0
        accepted = 0

        async def handler(ws):
            nonlocal accepted
            accepted += 1
            await ws.send('{"type":"active","data":{}}')
            await ws.send("not json")
            await ws.send('{"type":"metadata","data":{"name":"T"}}')
            await ws.close()

        async def on_event(t, d):
            events.append((t, d))

        async def on_connect():
            nonlocal connects
            connects += 1

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = spotify.SpotifyClient(
                f"http://127.0.0.1:{port}",
                on_event=on_event,
                on_connect=on_connect,
                retry=0.05,
            )
            client.start()
            try:
                for _ in range(100):
                    if connects >= 2:
                        break
                    await asyncio.sleep(0.02)
            finally:
                await client.close()
        self.assertGreaterEqual(connects, 2)
        self.assertGreaterEqual(accepted, 2)
        self.assertEqual(events[0], ("active", {}))
        self.assertEqual(events[1], ("metadata", {"name": "T"}))

    async def test_handler_exception_does_not_stop_stream(self):
        events = []

        async def handler(ws):
            await ws.send('{"type":"boom"}')
            await ws.send('{"type":"after","data":null}')
            await ws.wait_closed()

        async def on_event(t, d):
            events.append((t, d))
            if t == "boom":
                raise RuntimeError("x")

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = spotify.SpotifyClient(
                f"http://127.0.0.1:{port}", on_event=on_event, retry=0.05
            )
            client.start()
            try:
                with self.assertLogs("backend.spotify", "ERROR"):
                    for _ in range(100):
                        if len(events) >= 2:
                            break
                        await asyncio.sleep(0.02)
            finally:
                await client.close()
        self.assertEqual(events, [("boom", {}), ("after", {})])

    async def test_no_server_is_quiet(self):
        events = []

        async def on_event(t, d):
            events.append(t)

        client = spotify.SpotifyClient(
            f"http://127.0.0.1:{closed_port()}", on_event=on_event, retry=0.05
        )
        client.start()
        await asyncio.sleep(0.2)
        await client.close()
        self.assertEqual(events, [])


class DisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_on_disconnect_called_when_connection_ends(self):
        disconnects = 0

        async def handler(ws):
            await ws.close()

        async def on_disconnect():
            nonlocal disconnects
            disconnects += 1

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = spotify.SpotifyClient(
                f"http://127.0.0.1:{port}", on_disconnect=on_disconnect, retry=0.05
            )
            client.start()
            try:
                for _ in range(100):
                    if disconnects:
                        break
                    await asyncio.sleep(0.02)
            finally:
                await client.close()
        self.assertGreaterEqual(disconnects, 1)

    async def test_on_disconnect_not_called_when_connect_fails(self):
        disconnects = 0

        async def on_disconnect():
            nonlocal disconnects
            disconnects += 1

        client = spotify.SpotifyClient(
            f"http://127.0.0.1:{closed_port()}", on_disconnect=on_disconnect, retry=0.05
        )
        client.start()
        await asyncio.sleep(0.2)
        await client.close()
        self.assertEqual(disconnects, 0)


class HttpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []
        self.status_code = 200
        outer = self

        class H(BaseHTTPRequestHandler):
            def _handle(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                outer.calls.append((self.command, self.path, body))
                if self.path == "/status" and outer.status_code == 200:
                    out = b'{"track": {"name": "T"}}'
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                else:
                    self.send_response(outer.status_code)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            do_GET = do_POST = _handle

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.client = spotify.SpotifyClient(
            f"http://127.0.0.1:{self.httpd.server_address[1]}"
        )

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()

    async def test_pause_and_stop(self):
        self.status_code = 204
        self.assertTrue(await self.client.pause())
        self.assertTrue(await self.client.stop())
        self.assertEqual(
            [(m, p) for m, p, _ in self.calls],
            [("POST", "/player/pause"), ("POST", "/player/stop")],
        )

    async def test_play_body(self):
        self.assertTrue(await self.client.play("spotify:album:2", "spotify:track:1"))
        m, p, body = self.calls[0]
        self.assertEqual((m, p), ("POST", "/player/play"))
        self.assertEqual(
            json.loads(body),
            {"uri": "spotify:album:2", "skip_to_uri": "spotify:track:1"},
        )

    async def test_play_omits_skip_when_none(self):
        await self.client.play("spotify:album:2")
        self.assertEqual(json.loads(self.calls[0][2]), {"uri": "spotify:album:2"})

    async def test_status_dict_and_session(self):
        self.assertEqual(await self.client.status(), {"track": {"name": "T"}})
        self.assertTrue(await self.client.has_session())
        self.assertEqual(self.calls[0][:2], ("GET", "/status"))

    async def test_status_204_is_none(self):
        self.status_code = 204
        self.assertIsNone(await self.client.status())
        self.assertFalse(await self.client.has_session())

    async def test_http_error_status_is_false(self):
        self.status_code = 500
        self.assertFalse(await self.client.pause())


class FailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_failure_returns_false_or_none(self):
        client = spotify.SpotifyClient(f"http://127.0.0.1:{closed_port()}")
        self.assertFalse(await client.pause())
        self.assertIsNone(await client.status())
        self.assertIsNone(
            await spotify.fetch_bytes(f"http://127.0.0.1:{closed_port()}/x")
        )


    async def test_fetch_bytes_rejects_non_http_schemes(self):
        self.assertIsNone(await spotify.fetch_bytes("file:///etc/hosts"))


if __name__ == "__main__":
    unittest.main()
