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
        self.broadcast_encoder = mock.AsyncMock()
        self.dimmer = mock.Mock()
        self.drop = mock.AsyncMock(return_value=True)
        self.wait_free = mock.AsyncMock(return_value=True)
        self.owner = mock.Mock(return_value=None)
        self.spotify = mock.Mock()
        for name in ("deactivate", "pause", "set_volume"):
            setattr(self.spotify, name, mock.AsyncMock(return_value=True))
        self.spotify.active = False
        self.spotify.status = ""
        patches = [
            mock.patch.object(app, "player", self.player),
            mock.patch.object(app, "broadcast", self.broadcast),
            mock.patch.object(app, "broadcast_encoder", self.broadcast_encoder),
            mock.patch.object(app, "dimmer", self.dimmer),
            mock.patch.object(app, "drop_airplay_session", self.drop),
            mock.patch.object(app, "wait_dac_free", self.wait_free),
            mock.patch.object(app, "dac_owner_name", self.owner),
            mock.patch.object(app, "spotify", self.spotify),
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
        await app.receiver_begin("airplay")
        self.player.stop.assert_awaited_once()
        self.assertEqual(app.now_playing["state"], "idle")
        self.assertIsNone(app.now_playing["card_id"])
        msgs = broadcasts_of(self.broadcast, "receiver")
        self.assertEqual(msgs[-1]["source"], "airplay")
        self.wait_free.assert_awaited()
        self.dimmer.on_activity.assert_called()

    async def test_begin_is_idempotent(self):
        await app.receiver_begin("airplay")
        await app.receiver_begin("airplay")
        self.player.stop.assert_awaited_once()

    async def test_second_begin_waits_for_first_to_free_dac(self):
        gate = asyncio.Event()

        async def slow_free(card, **kw):
            await gate.wait()
            return True

        self.wait_free.side_effect = slow_free
        first = asyncio.create_task(app.receiver_begin("airplay"))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(app.receiver_begin("airplay"))
        await asyncio.sleep(0.01)
        self.assertFalse(second.done())
        gate.set()
        await asyncio.gather(first, second)
        self.player.stop.assert_awaited_once()

    async def test_end_returns_to_idle_nts(self):
        await app.receiver_begin("airplay")
        await app.receiver_end("airplay")
        self.assertIsNone(app.receiver_state.source)
        self.assertIsNone(broadcasts_of(self.broadcast, "receiver")[-1]["source"])
        self.player.play.assert_not_awaited()
        self.assertEqual(app.now_playing["state"], "idle")

    async def test_end_clears_track_info(self):
        await app.receiver_begin("airplay")
        await app.on_metadata_item("ssnc", "snam", b"Phone")
        await app.on_metadata_item("core", "minm", b"Song")
        await app.receiver_end("airplay")
        m = app.receiver_state.message()
        self.assertEqual((m["client"], m["title"]), ("", ""))

    async def test_encoder_ignored_while_receiving(self):
        await app.receiver_begin("airplay")
        self.broadcast.reset_mock()
        self.dimmer.reset_mock()
        await app.on_encoder_event({"event": "click"})
        self.assertEqual(self.broadcast_encoder.await_count, 0)
        self.dimmer.on_activity.assert_called_once()

    async def test_encoder_still_works_without_receiver(self):
        await app.on_encoder_event({"event": "click"})
        self.assertEqual(self.broadcast_encoder.await_count, 1)

    async def test_play_message_ignored_while_receiving(self):
        await app.receiver_begin("airplay")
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
            await app.receiver_begin("airplay")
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
            await app.receiver_begin("airplay")
            self.owner.return_value = "shairport-sync"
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
            await app.receiver_begin("airplay")
            gate.set()
            await task
        self.assertEqual(app.now_playing["state"], "idle")

    async def test_pres_cancels_backstop(self):
        # Review finding 2: AirPlay 2 resume is `pres`, not `prsm`.
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.05):
            await app.receiver_begin("airplay")
            await app.on_metadata_item("ssnc", "paus", b"")
            await app.on_metadata_item("ssnc", "pres", b"")
            await asyncio.sleep(0.1)
            self.assertEqual(app.receiver_state.source, "airplay")

    async def test_pres_after_backstop_relocks(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.receiver_begin("airplay")
            await app.on_metadata_item("ssnc", "paus", b"")
            await asyncio.sleep(0.05)
            await app.on_metadata_item("ssnc", "pres", b"")
            self.assertEqual(app.receiver_state.source, "airplay")

    async def test_begin_waits_only_for_mpv_to_release(self):
        # Review finding 3: when AirPlay itself holds the DAC (resume after
        # the backstop), begin mustn't stall waiting for it to be free.
        await app.receiver_begin("airplay")
        self.assertEqual(
            self.wait_free.await_args.kwargs.get("allow"), frozenset({"shairport-sync"})
        )

    async def test_play_drops_foreign_session(self):
        self.owner.return_value = "shairport-sync"
        order = []
        self.drop.side_effect = lambda: order.append("drop") or True
        self.player.play.side_effect = lambda url: order.append("play")
        await app._handle_play("channel-1")
        self.assertEqual(order, ["drop", "play"])
        self.spotify.deactivate.assert_not_awaited()
        self.assertEqual(self.wait_free.await_args.kwargs.get("allow"), frozenset({"mpv"}))

    async def test_play_stops_spotify_holding_dac(self):
        self.owner.return_value = "pipewire"
        await app._handle_play("channel-1")
        self.spotify.deactivate.assert_awaited()
        self.drop.assert_not_awaited()
        self.assertEqual(self.wait_free.await_args.kwargs.get("allow"), frozenset({"mpv"}))
        self.player.play.assert_awaited_once()

    async def test_play_unknown_owner_asks_both(self):
        self.owner.return_value = "aplay"
        await app._handle_play("channel-1")
        self.drop.assert_awaited()
        self.spotify.deactivate.assert_awaited()
        self.wait_free.assert_awaited()
        self.player.play.assert_awaited_once()

    async def test_play_does_not_drop_when_mpv_owns_dac(self):
        self.owner.return_value = "mpv"
        await app._handle_play("channel-1")
        self.owner.return_value = None
        await app._handle_play("channel-1")
        self.drop.assert_not_awaited()
        self.spotify.deactivate.assert_not_awaited()
        self.wait_free.assert_not_awaited()
        self.assertEqual(self.player.play.await_count, 2)

    async def test_begin_during_drop_wins(self):
        self.owner.return_value = "shairport-sync"

        async def drop_then_begin():
            await app.receiver_begin("airplay")
            return True

        self.drop.side_effect = drop_then_begin
        await app._handle_play("channel-1")
        self.player.play.assert_not_awaited()

    async def test_pause_backstop_ends_then_prsm_relocks(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.receiver_begin("airplay")
            await app.on_metadata_item("ssnc", "paus", b"")
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)
            await app.on_metadata_item("ssnc", "prsm", b"")
            self.assertEqual(app.receiver_state.source, "airplay")

    async def test_resume_cancels_backstop(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.05):
            await app.receiver_begin("airplay")
            await app.on_metadata_item("ssnc", "paus", b"")
            await app.on_metadata_item("ssnc", "prsm", b"")
            await asyncio.sleep(0.1)
            self.assertEqual(app.receiver_state.source, "airplay")

    async def test_metadata_before_begin_not_broadcast(self):
        await app.on_metadata_item("core", "minm", b"Song")
        self.assertEqual(broadcasts_of(self.broadcast, "receiver"), [])
        await app.receiver_begin("airplay")
        self.assertEqual(broadcasts_of(self.broadcast, "receiver")[-1]["title"], "Song")

    async def test_metadata_while_receiving_broadcasts(self):
        await app.receiver_begin("airplay")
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
        await app.receiver_begin("airplay")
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

    # ── several receiver sources ──────────────────────────────────────

    async def test_end_from_source_not_in_charge_is_ignored(self):
        await app.receiver_begin("spotify")
        await app.receiver_end("airplay")
        self.assertEqual(app.receiver_state.source, "spotify")

    async def test_airplay_begin_stops_lingering_spotify_session(self):
        self.spotify.active = True
        app.receiver_state.tracks["spotify"].title = "Old song"
        await app.receiver_begin("airplay")
        self.spotify.deactivate.assert_awaited()
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "")

    async def test_spotify_begin_does_not_stop_spotify(self):
        self.spotify.active = True
        await app.receiver_begin("spotify")
        self.spotify.deactivate.assert_not_awaited()
        self.drop.assert_not_awaited()

    async def test_spotify_begin_drops_airplay(self):
        await app.receiver_begin("airplay")
        await app.receiver_begin("spotify")
        self.drop.assert_awaited()
        self.assertEqual(app.receiver_state.source, "spotify")
        self.assertEqual(
            self.wait_free.await_args.kwargs.get("allow"), frozenset({"pipewire"})
        )

    async def test_spotify_begin_clears_dropped_airplay_buffer(self):
        await app.receiver_begin("airplay")
        await app.on_metadata_item("core", "minm", b"Old")
        self.assertEqual(app.receiver_state.tracks["airplay"].title, "Old")
        await app.receiver_begin("spotify")
        self.assertEqual(app.receiver_state.tracks["airplay"].title, "")

    async def test_nts_play_clears_dropped_airplay_buffer(self):
        await app.on_metadata_item("core", "minm", b"Old")
        self.owner.return_value = "shairport-sync"
        await app._handle_play("channel-1")
        self.drop.assert_awaited()
        self.assertEqual(app.receiver_state.tracks["airplay"].title, "")

    async def test_play_waits_two_seconds_for_dac(self):
        self.owner.return_value = "shairport-sync"
        await app._handle_play("channel-1")
        self.assertEqual(self.wait_free.await_args.kwargs.get("timeout"), 2.0)

    async def test_spotify_begin_drops_airplay_holding_dac(self):
        # Previous source was NTS (after the backstop), but a paused
        # AirPlay session still holds the DAC.
        self.owner.return_value = "shairport-sync"
        await app.receiver_begin("spotify")
        self.drop.assert_awaited()

    async def test_spotify_begin_leaves_airplay_alone_when_not_involved(self):
        await app.receiver_begin("spotify")
        self.drop.assert_not_awaited()

    async def test_begin_bumps_generation(self):
        before = app.receiver_state.generation
        await app.receiver_begin("airplay")
        await app.receiver_begin("spotify")
        self.assertEqual(app.receiver_state.generation, before + 2)

    async def test_same_source_begin_keeps_generation(self):
        await app.receiver_begin("airplay")
        gen = app.receiver_state.generation
        await app.receiver_begin("airplay")
        self.assertEqual(app.receiver_state.generation, gen)

    async def test_nts_play_stops_spotify_session(self):
        self.spotify.active = True
        order = []
        self.spotify.deactivate.side_effect = lambda: order.append("spotify-stop") or True
        self.player.play.side_effect = lambda url: order.append("play")
        await app._handle_play("channel-1")
        self.assertEqual(order, ["spotify-stop", "play"])
        self.wait_free.assert_awaited()

    async def test_backstop_for_airplay_does_not_end_spotify(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.receiver_begin("airplay")
            app._arm_receiver_pause_end("airplay")
            await app.receiver_begin("spotify")
            await asyncio.sleep(0.05)
            self.assertEqual(app.receiver_state.source, "spotify")

    async def test_stale_backstop_runner_does_not_end_other_source(self):
        # Even if a runner armed for AirPlay isn't cancelled in time, it
        # only ends AirPlay.
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.receiver_begin("spotify")
            task = asyncio.create_task(app._receiver_pause_end_runner("airplay"))
            await task
            self.assertEqual(app.receiver_state.source, "spotify")

    async def test_airplay_pause_ignored_while_spotify_in_charge(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.receiver_begin("spotify")
            await app.on_metadata_item("ssnc", "paus", b"")
            await asyncio.sleep(0.05)
            self.assertEqual(app.receiver_state.source, "spotify")

    async def test_airplay_metadata_not_broadcast_while_spotify_in_charge(self):
        await app.receiver_begin("spotify")
        self.broadcast.reset_mock()
        await app.on_metadata_item("ssnc", "snam", b"Phone")
        self.assertEqual(broadcasts_of(self.broadcast, "receiver"), [])

    async def test_artwork_endpoint_serves_source_in_charge(self):
        app.receiver_state.set_art("spotify", b"\x89PNGspot")
        await app.on_metadata_item("ssnc", "PICT", b"\xff\xd8air")
        await app.receiver_begin("spotify")
        resp = app.receiver_artwork()
        self.assertEqual(resp.media_type, "image/png")
        self.assertEqual(resp.body, b"\x89PNGspot")

    async def test_stale_hand_over_does_not_stop_newer_spotify(self):
        gate = asyncio.Event()
        calls = 0

        async def stop():
            nonlocal calls
            calls += 1
            if calls == 1:
                await gate.wait()

        self.player.stop.side_effect = stop
        self.spotify.active = True
        airplay = asyncio.create_task(app.receiver_begin("airplay"))
        await asyncio.sleep(0.01)
        await app.receiver_begin("spotify")
        gate.set()
        await airplay
        self.spotify.deactivate.assert_not_awaited()
        self.assertEqual(app.receiver_state.source, "spotify")
