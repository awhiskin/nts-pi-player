import unittest
from unittest import mock

from fastapi import HTTPException

from backend import app, receiver


def now_playing_pushes(bmock):
    return [c.args[0] for c in bmock.await_args_list if c.args[0].get("type") == "now_playing"]


class ParseTimecodeTests(unittest.TestCase):
    def test_numbers_are_seconds(self):
        self.assertEqual(app.parse_timecode(90), 90.0)
        self.assertEqual(app.parse_timecode(12.5), 12.5)
        self.assertEqual(app.parse_timecode("90"), 90.0)

    def test_clock_formats(self):
        self.assertEqual(app.parse_timecode("12:30"), 750.0)
        self.assertEqual(app.parse_timecode("1:02:03"), 3723.0)
        self.assertEqual(app.parse_timecode(" 0:05.5 "), 5.5)
        self.assertEqual(app.parse_timecode("-1:30"), -90.0)
        self.assertEqual(app.parse_timecode("+0:30"), 30.0)

    def test_rejects_garbage(self):
        for bad in ("", "abc", "1:2:3:4", "1:-5", "--5", "-+5", True, None, [], "nan", float("inf")):
            with self.assertRaises(ValueError, msg=repr(bad)):
                app.parse_timecode(bad)


class SeekTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.player = mock.Mock()
        self.player.seek = mock.AsyncMock(return_value={"error": "success"})
        self.broadcast = mock.AsyncMock()
        patches = [
            mock.patch.object(app, "player", self.player),
            mock.patch.object(app, "broadcast", self.broadcast),
            mock.patch.object(app, "dimmer", mock.Mock()),
            mock.patch.object(app, "receiver_state", receiver.ReceiverState()),
            mock.patch.object(app, "_current_card_id", "episode:show/ep"),
            mock.patch.dict(app.now_playing),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        app.now_playing.update(
            state="playing", card_id="episode:show/ep", card_kind="episode",
            is_live=False, elapsed=600.0, duration=3600.0, paused=False,
        )

    async def test_absolute_position(self):
        result = await app.seek(position=1200)
        self.player.seek.assert_awaited_once_with(1200.0)
        self.assertEqual(result, {"ok": True, "position": 1200.0, "duration": 3600.0})
        self.assertEqual(app.now_playing["elapsed"], 1200.0)
        self.assertEqual(now_playing_pushes(self.broadcast)[-1]["elapsed"], 1200.0)

    async def test_timecode_position(self):
        await app.seek(position="45:00")
        self.player.seek.assert_awaited_once_with(2700.0)

    async def test_relative_forward_and_back(self):
        await app.seek(delta=30)
        self.player.seek.assert_awaited_with(630.0)
        await app.seek(delta=-90)
        self.player.seek.assert_awaited_with(540.0)

    async def test_clamps_to_start(self):
        result = await app.seek(delta=-10_000)
        self.assertEqual(result["position"], 0.0)

    async def test_clamps_short_of_end_so_queue_does_not_advance(self):
        result = await app.seek(position=99_999)
        self.assertEqual(result["position"], 3600.0 - app.SEEK_END_MARGIN)

    async def test_works_while_paused(self):
        app.now_playing["paused"] = True
        result = await app.seek(delta=30)
        self.assertTrue(result["ok"])
        self.assertTrue(app.now_playing["paused"])

    async def test_needs_exactly_one_of_position_or_delta(self):
        for kwargs in ({}, {"position": 1, "delta": 1}):
            with self.assertRaises(app.SeekError) as cm:
                await app.seek(**kwargs)
            self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(app.SeekError) as cm:
            await app.seek(delta="soon")
        self.assertEqual(cm.exception.status, 400)
        self.player.seek.assert_not_awaited()

    async def test_refused_when_not_seekable(self):
        cases = [
            {"state": "idle"},
            {"state": "loading"},
            {"duration": None},
            {"duration": 0},
            {"is_live": True},
        ]
        for change in cases:
            with self.subTest(change=change), mock.patch.dict(app.now_playing, change):
                with self.assertRaises(app.SeekError) as cm:
                    await app.seek(delta=30)
                self.assertEqual(cm.exception.status, 409)
        with mock.patch.object(app, "_current_card_id", "mixtape:poolside"):
            with self.assertRaises(app.SeekError):
                await app.seek(delta=30)
        self.player.seek.assert_not_awaited()

    async def test_refused_while_receiver_active(self):
        app.receiver_state.source = "airplay"
        with self.assertRaises(app.SeekError) as cm:
            await app.seek(delta=30)
        self.assertEqual(cm.exception.status, 409)

    async def test_mpv_failure_leaves_elapsed_alone(self):
        self.player.seek.return_value = {"error": "property unavailable"}
        with self.assertRaises(app.SeekError) as cm:
            await app.seek(delta=30)
        self.assertEqual(cm.exception.status, 502)
        self.assertEqual(app.now_playing["elapsed"], 600.0)
        self.assertEqual(now_playing_pushes(self.broadcast), [])

    async def test_http_endpoint(self):
        self.assertEqual(
            await app.seek_endpoint({"delta": -30}),
            {"ok": True, "position": 570.0, "duration": 3600.0},
        )
        with self.assertRaises(HTTPException) as cm:
            await app.seek_endpoint({})
        self.assertEqual(cm.exception.status_code, 400)
        app.now_playing["state"] = "idle"
        with self.assertRaises(HTTPException) as cm:
            await app.seek_endpoint({"position": "10:00"})
        self.assertEqual(cm.exception.status_code, 409)

    async def test_get_relative(self):
        self.assertEqual((await app.seek_by(" 15"))["position"], 615.0)
        self.assertEqual((await app.seek_by("-30"))["position"], 585.0)
        self.assertEqual((await app.seek_by("+15"))["position"], 600.0)
        self.assertEqual((await app.seek_by("-1:30"))["position"], 510.0)
        with self.assertRaises(HTTPException) as cm:
            await app.seek_by("soon")
        self.assertEqual(cm.exception.status_code, 400)

    async def test_get_absolute(self):
        self.assertEqual((await app.seek_to("45:00"))["position"], 2700.0)
        self.assertEqual((await app.seek_to("90"))["position"], 90.0)
        app.now_playing["state"] = "idle"
        with self.assertRaises(HTTPException) as cm:
            await app.seek_to("10:00")
        self.assertEqual(cm.exception.status_code, 409)

    async def test_get_routes_are_registered(self):
        paths = {(r.path, m) for r in app.app.routes for m in getattr(r, "methods", ())}
        self.assertIn(("/seek/{amount}", "GET"), paths)
        self.assertIn(("/seek/to/{timecode}", "GET"), paths)

    async def test_websocket_message(self):
        await app.handle_message(mock.Mock(), {"type": "seek", "delta": 30})
        self.player.seek.assert_awaited_once_with(630.0)
        # Errors are swallowed on the socket: there's no one to answer.
        app.now_playing["state"] = "idle"
        await app.handle_message(mock.Mock(), {"type": "seek", "delta": 30})

    async def test_time_pos_none_during_seek_keeps_elapsed(self):
        await app.on_mpv_event({"event": "property-change", "name": "time-pos", "data": None})
        self.assertEqual(app.now_playing["elapsed"], 600.0)


if __name__ == "__main__":
    unittest.main()
