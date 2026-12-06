import asyncio
import json
import unittest
from unittest import mock

from fastapi import HTTPException, WebSocketDisconnect

from backend import app, receiver


def broadcasts_of(bmock, type_):
    return [c.args[0] for c in bmock.await_args_list if c.args[0].get("type") == type_]


class FakeRequest:
    def __init__(self, host):
        self.client = mock.Mock(host=host)


class AppReceiverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.player = mock.Mock()
        self.player.stop = mock.AsyncMock()
        self.player.play = mock.AsyncMock()
        self.player.pid = 123
        self.broadcast = mock.AsyncMock()
        self.dimmer = mock.Mock()
        self.drop = mock.AsyncMock(return_value=True)
        self.wait_free = mock.AsyncMock(return_value=True)
        self.dac_status = mock.Mock(return_value=("unknown", None))
        patches = [
            mock.patch.object(app, "player", self.player),
            mock.patch.object(app, "broadcast", self.broadcast),
            mock.patch.object(app, "dimmer", self.dimmer),
            mock.patch.object(app, "drop_airplay_session", self.drop),
            mock.patch.object(app, "wait_dac_free", self.wait_free),
            mock.patch.object(app, "dac_status", self.dac_status),
            mock.patch.object(app, "receiver_state", receiver.ReceiverState()),
            mock.patch.object(app, "resolve_play_url", return_value="http://stream"),
            mock.patch.object(app, "kick_schedule_refresh", mock.Mock()),
            mock.patch.dict(app.now_playing),
            mock.patch.dict(app._card_meta, clear=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(app._cancel_receiver_pause_end)

    async def _playing(self):
        await app._handle_play("channel-1")
        app.now_playing["state"] = "playing"
        self.player.play.reset_mock()
        self.broadcast.reset_mock()

    async def test_begin_stops_nts_and_locks(self):
        await self._playing()
        await app.receiver_begin()
        self.player.stop.assert_awaited_once()
        self.assertEqual(app.now_playing["state"], "idle")
        self.assertIsNone(app.now_playing["card_id"])
        msgs = broadcasts_of(self.broadcast, "receiver")
        self.assertEqual(msgs[-1]["source"], "airplay")
        self.wait_free.assert_awaited()
        self.dimmer.on_activity.assert_called()

    async def test_begin_is_idempotent(self):
        await app.receiver_begin()
        await app.receiver_begin()
        self.player.stop.assert_awaited_once()

    async def test_second_begin_waits_for_first_to_free_dac(self):
        gate = asyncio.Event()

        async def slow_free(card, **kw):
            await gate.wait()
            return True

        self.wait_free.side_effect = slow_free
        first = asyncio.create_task(app.receiver_begin())
        await asyncio.sleep(0.01)
        second = asyncio.create_task(app.receiver_begin())
        await asyncio.sleep(0.01)
        self.assertFalse(second.done())
        gate.set()
        await asyncio.gather(first, second)
        self.player.stop.assert_awaited_once()

    async def test_end_returns_to_idle_nts(self):
        await app.receiver_begin()
        await app.receiver_end()
        self.assertIsNone(app.receiver_state.source)
        self.assertIsNone(broadcasts_of(self.broadcast, "receiver")[-1]["source"])
        self.player.play.assert_not_awaited()
        self.assertEqual(app.now_playing["state"], "idle")

    async def test_end_clears_track_info(self):
        await app.receiver_begin()
        await app.on_metadata_item("ssnc", "snam", b"Phone")
        await app.on_metadata_item("core", "minm", b"Song")
        await app.receiver_end()
        m = app.receiver_state.message()
        self.assertEqual((m["client"], m["title"]), ("", ""))

    async def test_encoder_ignored_while_receiving(self):
        await app.receiver_begin()
        self.broadcast.reset_mock()
        self.dimmer.reset_mock()
        await app.on_encoder_event({"event": "click"})
        self.assertEqual(broadcasts_of(self.broadcast, "encoder"), [])
        self.dimmer.on_activity.assert_called_once()

    async def test_encoder_still_works_without_receiver(self):
        await app.on_encoder_event({"event": "click"})
        self.assertEqual(len(broadcasts_of(self.broadcast, "encoder")), 1)

    async def test_play_message_ignored_while_receiving(self):
        await app.receiver_begin()
        for msg in ({"type": "play", "card_id": "channel-1"}, {"type": "set_volume", "value": 10},
                    {"type": "stop"}, {"type": "pause"}, {"type": "resume"}):
            await app.handle_message(mock.Mock(), msg)
        await asyncio.sleep(0.01)
        self.player.play.assert_not_awaited()
        self.player.stop.assert_awaited_once()  # only begin's stop

    async def test_begin_during_resolve_abandons_play(self):
        gate = asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow_resolve(card_id):
            fut = asyncio.run_coroutine_threadsafe(gate.wait(), loop)
            fut.result(timeout=2)
            return "http://stream"

        with mock.patch.object(app, "resolve_play_url", side_effect=slow_resolve):
            task = asyncio.create_task(app._handle_play("channel-1"))
            await asyncio.sleep(0.05)
            await app.receiver_begin()
            gate.set()
            await task
        self.player.play.assert_not_awaited()
        self.assertEqual(app.now_playing["state"], "idle")

    async def test_begin_during_resolve_does_not_drop_airplay(self):
        # Review finding 1: after begin, shairport-sync holds the DAC, so a
        # stale play must not see "busy, not mpv" and drop the session.
        gate = asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow_resolve(card_id):
            asyncio.run_coroutine_threadsafe(gate.wait(), loop).result(timeout=2)
            return "http://stream"

        with mock.patch.object(app, "resolve_play_url", side_effect=slow_resolve):
            task = asyncio.create_task(app._handle_play("channel-1"))
            await asyncio.sleep(0.05)
            await app.receiver_begin()
            self.dac_status.return_value = ("busy", 4242)
            gate.set()
            await task
        self.drop.assert_not_awaited()
        self.player.play.assert_not_awaited()

    async def test_failed_resolve_after_begin_stays_idle(self):
        # Review finding 12: no "Not available" error left behind the overlay.
        gate = asyncio.Event()
        loop = asyncio.get_running_loop()

        def failing_resolve(card_id):
            asyncio.run_coroutine_threadsafe(gate.wait(), loop).result(timeout=2)
            return None

        with mock.patch.object(app, "resolve_play_url", side_effect=failing_resolve):
            task = asyncio.create_task(app._handle_play("channel-1"))
            await asyncio.sleep(0.05)
            await app.receiver_begin()
            gate.set()
            await task
        self.assertEqual(app.now_playing["state"], "idle")

    async def test_pres_cancels_backstop(self):
        # Review finding 2: AirPlay 2 resume is `pres`, not `prsm`.
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.05):
            await app.receiver_begin()
            await app.on_metadata_item("ssnc", "paus", b"")
            await app.on_metadata_item("ssnc", "pres", b"")
            await asyncio.sleep(0.1)
            self.assertEqual(app.receiver_state.source, "airplay")

    async def test_pres_after_backstop_relocks(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.receiver_begin()
            await app.on_metadata_item("ssnc", "paus", b"")
            await asyncio.sleep(0.05)
            await app.on_metadata_item("ssnc", "pres", b"")
            self.assertEqual(app.receiver_state.source, "airplay")

    async def test_begin_waits_only_for_mpv_to_release(self):
        # Review finding 3: when AirPlay itself holds the DAC (resume after
        # the backstop), begin mustn't stall waiting for it to be free.
        await app.receiver_begin()
        self.assertEqual(self.wait_free.await_args.kwargs.get("held_by"), 123)

    async def test_play_drops_foreign_session(self):
        self.dac_status.return_value = ("busy", 999)
        order = []
        self.drop.side_effect = lambda: order.append("drop") or True
        self.player.play.side_effect = lambda url: order.append("play")
        await app._handle_play("channel-1")
        self.assertEqual(order, ["drop", "play"])
        self.wait_free.assert_awaited()

    async def test_play_does_not_drop_when_mpv_owns_dac(self):
        self.dac_status.return_value = ("busy", 123)
        await app._handle_play("channel-1")
        self.dac_status.return_value = ("unknown", None)
        await app._handle_play("channel-1")
        self.dac_status.return_value = ("free", None)
        await app._handle_play("channel-1")
        self.drop.assert_not_awaited()
        self.assertEqual(self.player.play.await_count, 3)

    async def test_begin_during_drop_wins(self):
        self.dac_status.return_value = ("busy", 999)

        async def drop_then_begin():
            await app.receiver_begin()
            return True

        self.drop.side_effect = drop_then_begin
        await app._handle_play("channel-1")
        self.player.play.assert_not_awaited()

    async def test_pause_backstop_ends_then_prsm_relocks(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.receiver_begin()
            await app.on_metadata_item("ssnc", "paus", b"")
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)
            await app.on_metadata_item("ssnc", "prsm", b"")
            self.assertEqual(app.receiver_state.source, "airplay")

    async def test_resume_cancels_backstop(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.05):
            await app.receiver_begin()
            await app.on_metadata_item("ssnc", "paus", b"")
            await app.on_metadata_item("ssnc", "prsm", b"")
            await asyncio.sleep(0.1)
            self.assertEqual(app.receiver_state.source, "airplay")

    async def test_metadata_before_begin_not_broadcast(self):
        await app.on_metadata_item("core", "minm", b"Song")
        self.assertEqual(broadcasts_of(self.broadcast, "receiver"), [])
        await app.receiver_begin()
        self.assertEqual(broadcasts_of(self.broadcast, "receiver")[-1]["title"], "Song")

    async def test_metadata_while_receiving_broadcasts(self):
        await app.receiver_begin()
        await app.on_metadata_item("ssnc", "snam", b"Phone")
        self.assertEqual(broadcasts_of(self.broadcast, "receiver")[-1]["client"], "Phone")

    async def test_hook_endpoints_loopback_only(self):
        self.assertEqual(await app.airplay_begin(FakeRequest("127.0.0.1")), {"ok": True})
        self.assertEqual(app.receiver_state.source, "airplay")
        with self.assertRaises(HTTPException) as cm:
            await app.airplay_end(FakeRequest("192.168.1.5"))
        self.assertEqual(cm.exception.status_code, 403)
        self.assertEqual(app.receiver_state.source, "airplay")
        self.assertEqual(await app.airplay_end(FakeRequest("::1")), {"ok": True})
        self.assertIsNone(app.receiver_state.source)

    async def test_artwork_endpoint(self):
        with self.assertRaises(HTTPException) as cm:
            app.receiver_artwork()
        self.assertEqual(cm.exception.status_code, 404)
        await app.on_metadata_item("ssnc", "PICT", b"\xff\xd8img")
        resp = app.receiver_artwork()
        self.assertEqual(resp.media_type, "image/jpeg")
        self.assertEqual(resp.body, b"\xff\xd8img")

    async def test_new_client_gets_receiver_message(self):
        sent = []
        ws = mock.Mock()
        ws.accept = mock.AsyncMock()
        ws.send_text = mock.AsyncMock(side_effect=sent.append)
        ws.receive_text = mock.AsyncMock(side_effect=WebSocketDisconnect())
        with mock.patch.object(app, "_schedule", {}):
            await app.websocket_endpoint(ws)
        types = [json.loads(s)["type"] for s in sent]
        self.assertEqual(types[:2], ["now_playing", "receiver"])
