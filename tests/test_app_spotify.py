import asyncio
import unittest
from unittest import mock

from backend import app, receiver
from tests.soloist_items import spotify_item


def broadcasts_of(bmock, type_):
    return [c.args[0] for c in bmock.await_args_list if c.args[0].get("type") == type_]


class AppSpotifyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.player = mock.Mock()
        self.player.stop = mock.AsyncMock()
        self.player.play = mock.AsyncMock()
        self.broadcast = mock.AsyncMock()
        self.broadcast_encoder = mock.AsyncMock()
        self.dimmer = mock.Mock()
        self.drop = mock.AsyncMock(return_value=True)
        self.wait_free = mock.AsyncMock(return_value=True)
        self.owner = mock.Mock(return_value=None)
        self.spotify = mock.Mock()
        for name in ("deactivate", "pause", "play", "set_volume"):
            setattr(self.spotify, name, mock.AsyncMock(return_value=True))
        self.spotify.active = False
        self.spotify.status = ""
        self.fetch = mock.AsyncMock(return_value=None)
        self.mute = mock.AsyncMock()
        self.real_set_muted = app._set_spotify_muted
        patches = [
            mock.patch.object(app, "player", self.player),
            mock.patch.object(app, "broadcast", self.broadcast),
            mock.patch.object(app, "broadcast_encoder", self.broadcast_encoder),
            mock.patch.object(app, "dimmer", self.dimmer),
            mock.patch.object(app, "drop_airplay_session", self.drop),
            mock.patch.object(app, "wait_dac_free", self.wait_free),
            mock.patch.object(app, "dac_owner_name", self.owner),
            mock.patch.object(app, "spotify", self.spotify),
            mock.patch.object(app, "fetch_bytes", self.fetch),
            mock.patch.object(app, "receiver_state", receiver.ReceiverState()),
            # Connected to an idle Soloist (snapshot already seen).
            mock.patch.object(app, "_spotify_was_active", False),
            mock.patch.object(app, "_spotify_volume_reset_pending", False),
            mock.patch.object(app, "_spotify_settle_task", None),
            mock.patch.object(app, "_spotify_knob_at", None),
            mock.patch.object(app, "_spotify_target_volume", 25),
            mock.patch.object(app, "SPOTIFY_SETTLE_SECONDS", 0.02),
            mock.patch.object(app, "_set_spotify_muted", self.mute),
            mock.patch.object(app, "_spotify_art_tasks", set()),
            mock.patch.object(app, "SPOTIFY_START_VOLUME", 25),
            mock.patch.object(app, "resolve_play_url", return_value="http://stream"),
            mock.patch.object(app, "kick_schedule_refresh", mock.Mock()),
            mock.patch.dict(app.now_playing),
            mock.patch.dict(app._card_meta, clear=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addAsyncCleanup(self._cancel_backstop)

    async def _cancel_backstop(self):
        # Inside the loop: going active leaves a backstop armed.
        app._cancel_receiver_pause_end()
        app._cancel_spotify_settle()

    async def _drain_art(self):
        while app._spotify_art_tasks:
            await asyncio.gather(*list(app._spotify_art_tasks))

    async def ev(self, type_, **msg):
        """Deliver a Soloist event the way SpotifyClient does: its state
        is updated first, then on_event gets the whole message."""
        msg = {"type": type_, **msg}
        if "is_active" in msg and type_ in ("auth_state", "device_changed", "playback_state"):
            self.spotify.active = bool(msg["is_active"])
        if type_ in ("playback_state", "playback_changed") and "status" in msg:
            self.spotify.status = msg["status"]
        await app.on_spotify_event(type_, msg)

    async def snapshot(self, is_active, status="idle", item=None):
        """A (re)connect: on_connect, then the auth_state and
        playback_state Soloist sends to every new client."""
        await app.on_spotify_connect()
        await self.ev("auth_state", logged_in=True, is_active=is_active)
        extra = {"item": item} if item is not None else {}
        await self.ev(
            "playback_state", status=status, is_active=is_active, volume=25, **extra
        )

    async def start_session(self, item=None, phone_volume=50):
        """The recorded session start, from someone picking the Pi."""
        item = item or spotify_item()
        await self.ev("device_changed", is_active=True)
        await self.ev("track_changed", item=item)
        await self.ev("playback_changed", status="buffering")
        await self.ev("playback_state", status="buffering", is_active=True, item=item, volume=25)
        await self.ev("volume_changed", volume=phone_volume)
        await self.ev("playback_changed", status="playing")
        await self.ev("playback_state", status="playing", is_active=True, item=item, volume=phone_volume)

    async def skip(self, item):
        await self.ev("track_changed", item=item)
        await self.ev("playback_changed", status="buffering")
        await self.ev("playback_state", status="buffering", is_active=True, item=item)
        await self.ev("playback_changed", status="playing")
        await self.ev("playback_state", status="playing", is_active=True, item=item)

    async def pause(self, item=None):
        await self.ev("playback_changed", status="paused")
        await self.ev("playback_state", status="paused", is_active=True, item=item or spotify_item())

    async def resume(self, item=None):
        await self.ev("playback_changed", status="playing")
        await self.ev("playback_state", status="playing", is_active=True, item=item or spotify_item())

    async def go_inactive(self):
        await self.ev("device_changed", is_active=False)

    # ── begin / end ────────────────────────────────────────────────────

    async def test_active_begins_and_stops_nts(self):
        await app._handle_play("channel-1")
        app.now_playing["state"] = "playing"
        await self.ev("device_changed", is_active=True)
        self.player.stop.assert_awaited()
        self.assertEqual(app.receiver_state.source, "spotify")
        self.assertEqual(app.now_playing["state"], "idle")
        self.assertEqual(
            self.wait_free.await_args.kwargs.get("allow"), frozenset({"pipewire"})
        )

    async def test_active_alone_hands_back_after_backstop(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await self.ev("device_changed", is_active=True)
            self.assertEqual(app.receiver_state.source, "spotify")
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)

    async def test_active_then_buffering_keeps_spotify(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await self.ev("device_changed", is_active=True)
            await self.ev("playback_changed", status="buffering")
            await asyncio.sleep(0.05)
            self.assertEqual(app.receiver_state.source, "spotify")

    async def test_paused_arms_backstop_then_playing_cancels(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.05):
            await self.start_session()
            await self.pause()
            await self.resume()
            await asyncio.sleep(0.1)
            self.assertEqual(app.receiver_state.source, "spotify")

    async def test_paused_hands_back_after_backstop(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await self.start_session()
            await self.pause()
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)

    async def test_idle_arms_backstop(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await self.start_session()
            await self.ev("playback_changed", status="idle")
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)

    async def test_playing_after_backstop_relocks_and_keeps_title(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await self.start_session()
            await self.pause()
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)
            await self.ev("playback_changed", status="playing")
            self.assertEqual(app.receiver_state.source, "spotify")
            self.assertEqual(app.receiver_state.message()["title"], "Be With Me")

    async def test_paused_state_after_backstop_does_not_retake(self):
        # The session is still active but handed back to NTS: a repeated
        # paused playback_state (is_active true) mustn't take over again.
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await self.start_session()
            await self.pause()
            await asyncio.sleep(0.05)
            self.player.stop.reset_mock()
            await self.ev("playback_state", status="paused", is_active=True, item=spotify_item())
            self.assertIsNone(app.receiver_state.source)
            self.player.stop.assert_not_awaited()

    async def test_repeated_active_state_does_not_rearm_backstop(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await self.start_session()
            await self.ev("playback_state", status="playing", is_active=True, item=spotify_item())
            await self.ev("auth_state", logged_in=True, is_active=True)
            await asyncio.sleep(0.05)
            self.assertEqual(app.receiver_state.source, "spotify")

    async def test_pause_ignored_when_spotify_not_in_charge(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.receiver_begin("airplay")
            await self.ev("playback_changed", status="paused")
            await asyncio.sleep(0.05)
            self.assertEqual(app.receiver_state.source, "airplay")

    async def test_inactive_ends_and_clears(self):
        await self.start_session()
        await self.go_inactive()
        self.assertIsNone(app.receiver_state.source)
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "")
        self.assertIsNone(broadcasts_of(self.broadcast, "receiver")[-1]["source"])

    async def test_inactive_playback_state_ends_without_refilling_buffer(self):
        await self.start_session()
        await self.ev("playback_state", status="idle", is_active=False, item=spotify_item())
        self.assertIsNone(app.receiver_state.source)
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "")

    async def test_logged_out_auth_state_alone_does_not_end(self):
        await self.start_session()
        await self.ev("auth_state", logged_in=False)
        self.assertEqual(app.receiver_state.source, "spotify")

    async def test_account_switch_does_not_end(self):
        # Recorded: a second account picks the Pi while the first is
        # playing on it.
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.05):
            await self.start_session(item=spotify_item(title="Old", uri="spotify:track:old"))
            self.spotify.set_volume.reset_mock()
            self.broadcast.reset_mock()
            self.player.stop.reset_mock()
            new = spotify_item(title="New", uri="spotify:track:new")
            await self.ev("auth_state", logged_in=False, is_active=False)
            await self.ev("auth_state", logged_in=True, is_active=False)
            await self.start_session(item=new, phone_volume=100)
            await asyncio.sleep(0.1)
        self.assertEqual(app.receiver_state.source, "spotify")
        sources = [m["source"] for m in broadcasts_of(self.broadcast, "receiver")]
        self.assertNotIn(None, sources)
        self.player.stop.assert_not_awaited()  # no second hand-over
        self.assertEqual(app.receiver_state.message()["title"], "New")
        # A new session: the new phone's remembered volume is reset.
        self.assertTrue(self.spotify.set_volume.await_args_list)
        self.assertTrue(all(c.args == (25,) for c in self.spotify.set_volume.await_args_list))
        self.mute.assert_any_await(True)

    async def test_account_switch_that_never_plays_hands_back(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await self.start_session()
            await self.ev("auth_state", logged_in=False, is_active=False)
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)

    # ── volume ─────────────────────────────────────────────────────────

    def muted(self):
        """The output's mute state as the app last set it (None: never)."""
        return self.mute.await_args.args[0] if self.mute.await_args else None

    async def test_session_start_mutes_until_volume_settles(self):
        # Seen on the Pi: the phone's 100% came ~0.25 s *after* playing.
        await self.ev("device_changed", is_active=True)
        self.assertIs(self.muted(), True)
        await self.ev("playback_changed", status="buffering")
        await self.ev("playback_changed", status="playing")
        self.spotify.set_volume.assert_awaited_once_with(25)
        self.assertIs(self.muted(), True)
        await self.ev("volume_changed", volume=100)
        self.assertEqual(self.spotify.set_volume.await_count, 2)
        self.spotify.set_volume.assert_awaited_with(25)
        self.assertIs(self.muted(), True)
        await asyncio.sleep(0.06)
        self.assertIs(self.muted(), False)

    async def test_phone_volume_before_playing_is_corrected_at_once(self):
        await self.ev("device_changed", is_active=True)
        await self.ev("volume_changed", volume=100)
        self.spotify.set_volume.assert_awaited_once_with(25)
        self.assertIs(self.muted(), True)

    async def test_our_own_volume_echo_is_not_reset_again(self):
        await self.ev("device_changed", is_active=True)
        await self.ev("volume_changed", volume=25)
        self.spotify.set_volume.assert_not_awaited()

    async def test_volume_changes_after_settling_are_left_alone(self):
        await self.start_session(phone_volume=100)
        await asyncio.sleep(0.06)
        self.assertIs(self.muted(), False)
        self.spotify.set_volume.reset_mock()
        await self.ev("volume_changed", volume=60)  # someone turns it up
        await self.pause()
        await self.resume()
        await self.skip(spotify_item(uri="spotify:track:2"))
        self.spotify.set_volume.assert_not_awaited()
        self.assertIs(self.muted(), False)

    async def test_each_session_mutes_and_resets_again(self):
        await self.start_session(phone_volume=100)
        await asyncio.sleep(0.06)
        await self.go_inactive()
        self.spotify.set_volume.reset_mock()
        self.mute.reset_mock()
        await self.start_session(phone_volume=80)
        self.mute.assert_any_await(True)
        self.assertTrue(self.spotify.set_volume.await_args_list)
        self.assertTrue(all(c.args == (25,) for c in self.spotify.set_volume.await_args_list))

    async def test_session_ending_before_settling_unmutes(self):
        await self.ev("device_changed", is_active=True)
        await self.go_inactive()
        self.assertIs(self.muted(), False)
        self.spotify.set_volume.reset_mock()
        await asyncio.sleep(0.06)
        await self.ev("volume_changed", volume=100)
        self.spotify.set_volume.assert_not_awaited()

    async def test_reconnect_unmutes(self):
        await self.ev("device_changed", is_active=True)
        await app.on_spotify_disconnect()
        await app.on_spotify_connect()
        self.assertIs(self.muted(), False)

    async def test_mute_without_pipewire_is_harmless(self):
        with mock.patch.object(app, "SOLOIST_RUNTIME_DIR", "/nonexistent"), \
             mock.patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError):
            with self.assertLogs(app.log, "WARNING"):
                await self.real_set_muted(True)  # logs, doesn't raise

    async def test_skip_does_not_reset_volume(self):
        await self.start_session()
        self.spotify.set_volume.reset_mock()
        await self.skip(spotify_item(title="Next", uri="spotify:track:2"))
        self.spotify.set_volume.assert_not_awaited()
        self.assertEqual(app.receiver_state.message()["title"], "Next")

    # ── knob ───────────────────────────────────────────────────────────

    async def settled_session(self, phone_volume=50):
        await self.start_session(phone_volume=phone_volume)
        await asyncio.sleep(0.06)  # past SPOTIFY_SETTLE_SECONDS
        self.spotify.set_volume.reset_mock()
        self.broadcast.reset_mock()

    async def turn(self, direction, times=1):
        for _ in range(times):
            await app.on_encoder_event({"event": "rotate", "direction": direction, "velocity": 1})

    def last_receiver(self):
        return broadcasts_of(self.broadcast, "receiver")[-1]

    async def test_knob_turn_steps_spotify_volume(self):
        await self.settled_session()
        await self.turn("cw")
        self.spotify.set_volume.assert_awaited_with(30)
        self.assertEqual(self.last_receiver()["volume"], 30)
        await self.turn("cw", 2)
        self.spotify.set_volume.assert_awaited_with(40)
        await self.turn("ccw")
        self.spotify.set_volume.assert_awaited_with(35)
        # The knob doesn't reach the UIs (no navigation underneath).
        self.assertEqual(self.broadcast_encoder.await_count, 0)

    async def test_knob_volume_clamps(self):
        await self.settled_session()
        await self.turn("ccw", 8)
        self.spotify.set_volume.assert_awaited_with(0)
        self.assertEqual(self.last_receiver()["volume"], 0)
        await self.turn("cw", 25)
        self.spotify.set_volume.assert_awaited_with(100)

    async def test_knob_starts_from_the_phones_volume(self):
        await self.settled_session()
        await self.ev("volume_changed", volume=62)  # turned on the phone
        self.assertEqual(self.last_receiver()["volume"], 62)
        await self.turn("cw")
        self.spotify.set_volume.assert_awaited_with(67)

    async def test_late_echo_of_a_knob_step_doesnt_pull_it_back(self):
        await self.settled_session()
        await self.turn("cw", 2)  # 30, then 35
        await self.ev("volume_changed", volume=30)  # Soloist's echo of the first
        self.assertEqual(self.last_receiver()["volume"], 35)
        await self.turn("cw")
        self.spotify.set_volume.assert_awaited_with(40)

    async def test_phone_volume_shows_again_after_knob_goes_quiet(self):
        with mock.patch.object(app, "SPOTIFY_KNOB_QUIET_SECONDS", 0.02):
            await self.settled_session()
            await self.turn("cw")
            await asyncio.sleep(0.04)
            await self.ev("volume_changed", volume=70)
            self.assertEqual(self.last_receiver()["volume"], 70)

    async def test_knob_press_pauses_and_resumes(self):
        await self.settled_session()
        await app.on_encoder_event({"event": "click"})
        self.spotify.pause.assert_awaited_once()
        self.spotify.play.assert_not_awaited()
        await self.pause()
        await app.on_encoder_event({"event": "click"})
        self.spotify.play.assert_awaited_once()

    async def test_knob_other_press_events_do_nothing(self):
        await self.settled_session()
        for event in ("press_start", "press_end", "back"):
            await app.on_encoder_event({"event": event})
        self.spotify.pause.assert_not_awaited()
        self.spotify.play.assert_not_awaited()
        self.spotify.set_volume.assert_not_awaited()

    async def test_knob_turn_while_settling_changes_the_target(self):
        await self.ev("device_changed", is_active=True)
        await self.ev("playback_changed", status="playing")
        self.spotify.set_volume.reset_mock()
        await self.turn("cw")  # 25 -> 30
        self.spotify.set_volume.assert_awaited_once_with(30)
        self.assertEqual(self.last_receiver()["volume"], 30)
        self.assertIs(self.muted(), True)  # still settling
        # The phone's own level arrives after the turn: set back to 30.
        await self.ev("volume_changed", volume=100)
        self.spotify.set_volume.assert_awaited_with(30)
        self.assertEqual(self.last_receiver()["volume"], 30)
        await asyncio.sleep(0.06)
        self.assertIs(self.muted(), False)
        self.assertTrue(all(c.args == (30,) for c in self.spotify.set_volume.await_args_list))

    async def test_knob_turn_before_playing_sets_the_first_play_volume(self):
        await self.ev("device_changed", is_active=True)
        await self.turn("ccw")  # 25 -> 20
        self.spotify.set_volume.reset_mock()
        await self.ev("playback_changed", status="playing")
        self.spotify.set_volume.assert_awaited_once_with(20)

    async def test_receiver_shows_start_volume_while_settling(self):
        await self.ev("device_changed", is_active=True)
        await self.ev("volume_changed", volume=100)  # the phone's, reset
        self.assertEqual(self.last_receiver()["volume"], 25)

    async def test_session_end_forgets_the_volume(self):
        await self.settled_session()
        await self.go_inactive()
        self.assertIsNone(app.receiver_state.spotify_volume)

    async def test_knob_still_ignored_for_airplay(self):
        app.receiver_state.source = "airplay"
        await self.turn("cw")
        await app.on_encoder_event({"event": "click"})
        self.spotify.set_volume.assert_not_awaited()
        self.spotify.pause.assert_not_awaited()
        self.assertEqual(self.broadcast_encoder.await_count, 0)
        self.assertIsNone(app.receiver_state.message()["volume"])

    async def test_start_volume_from_env_clamped(self):
        self.assertEqual(app._spotify_start_volume("40"), 40)
        self.assertEqual(app._spotify_start_volume("150"), 100)
        self.assertEqual(app._spotify_start_volume("-5"), 0)
        self.assertEqual(app._spotify_start_volume("loud"), 25)
        self.assertEqual(app._spotify_start_volume(None), 25)

    # ── connect / disconnect ───────────────────────────────────────────

    async def test_connect_snapshot_playing_begins_without_volume_reset(self):
        # Backend restarted mid-playback.
        await self.snapshot(True, "playing", item=spotify_item())
        self.assertEqual(app.receiver_state.source, "spotify")
        self.assertEqual(app.receiver_state.message()["title"], "Be With Me")
        await self.resume()
        self.spotify.set_volume.assert_not_awaited()

    async def test_connect_snapshot_paused_only_loads_metadata(self):
        await self.snapshot(True, "paused", item=spotify_item())
        self.assertIsNone(app.receiver_state.source)
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "Be With Me")
        self.player.stop.assert_not_awaited()

    async def test_connect_snapshot_inactive_does_nothing(self):
        await self.snapshot(False)
        self.assertIsNone(app.receiver_state.source)
        self.player.stop.assert_not_awaited()
        self.assertEqual(broadcasts_of(self.broadcast, "receiver"), [])

    async def test_connect_snapshot_inactive_ends_spotify_in_charge(self):
        await self.start_session()
        await app.on_spotify_disconnect()
        await self.snapshot(False)
        self.assertIsNone(app.receiver_state.source)
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "")
        self.assertIsNone(broadcasts_of(self.broadcast, "receiver")[-1]["source"])

    async def test_connect_snapshot_paused_arms_backstop_when_spotify_in_charge(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await self.start_session()
            await app.on_spotify_disconnect()
            await self.snapshot(True, "paused", item=spotify_item())
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)

    async def test_reconnect_before_first_playing_does_not_reset_volume(self):
        await self.ev("device_changed", is_active=True)
        await self.ev("volume_changed", volume=100)
        self.spotify.set_volume.reset_mock()
        await app.on_spotify_disconnect()
        await self.snapshot(True, "buffering")
        await self.resume()
        self.spotify.set_volume.assert_not_awaited()

    async def test_disconnect_arms_backstop_when_spotify_in_charge(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await self.start_session()
            await app.on_spotify_disconnect()
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)

    async def test_disconnect_ignored_when_spotify_not_in_charge(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.receiver_begin("airplay")
            await app.on_spotify_disconnect()
            await asyncio.sleep(0.05)
            self.assertEqual(app.receiver_state.source, "airplay")

    # ── other sources take over ────────────────────────────────────────

    async def test_nts_play_deactivates_paused_spotify(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await self.start_session()
            await self.pause()
            await asyncio.sleep(0.05)  # backstop: back to NTS, still active
        order = []
        self.spotify.deactivate.side_effect = lambda: order.append("deactivate") or True
        self.player.play.side_effect = lambda url: order.append("play")
        await app._handle_play("channel-1")
        self.assertEqual(order, ["deactivate", "play"])
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "")

    async def test_soloist_absent_nts_plays(self):
        # Soloist not running: the client is disconnected (inactive) and
        # its commands fail fast.
        self.spotify.deactivate.return_value = False
        await app._handle_play("channel-1")
        self.spotify.deactivate.assert_not_awaited()
        self.player.play.assert_awaited_once_with("http://stream")
        self.assertIsNone(app.receiver_state.source)
        # Something unknown holds the DAC: Spotify is asked too, fails
        # (no Soloist), and NTS still plays.
        self.owner.return_value = "aplay"
        await app._handle_play("channel-1")
        self.spotify.deactivate.assert_awaited_once()
        self.assertEqual(self.player.play.await_count, 2)

    async def test_owner_pipewire_released_for_nts(self):
        self.owner.return_value = "pipewire"
        await app._handle_play("channel-1")
        self.spotify.deactivate.assert_awaited_once()
        self.drop.assert_not_awaited()
        self.assertEqual(self.wait_free.await_args.kwargs.get("allow"), frozenset({"mpv"}))
        self.player.play.assert_awaited_once()

    async def test_airplay_begin_deactivates_active_spotify(self):
        await self.start_session()
        await app.receiver_begin("airplay")
        self.spotify.deactivate.assert_awaited_once()
        self.assertEqual(app.receiver_state.source, "airplay")
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "")
        # Soloist confirms; that mustn't end AirPlay.
        await self.go_inactive()
        self.assertEqual(app.receiver_state.source, "airplay")

    # ── track, cover art ───────────────────────────────────────────────

    async def test_track_changed_fills_buffer_and_fetches_large_cover(self):
        self.fetch.return_value = b"\xff\xd8img"
        await self.ev("device_changed", is_active=True)
        self.broadcast.reset_mock()
        await self.ev("track_changed", item=spotify_item())
        await self._drain_art()
        t = app.receiver_state.tracks["spotify"]
        self.assertEqual((t.title, t.artist, t.album), ("Be With Me", "A, B", "Album"))
        self.fetch.assert_awaited_once()
        self.assertEqual(self.fetch.await_args.args[0], "https://img/large")
        resp = app.receiver_artwork()
        self.assertEqual(resp.body, b"\xff\xd8img")
        self.assertEqual(resp.media_type, "image/jpeg")
        msg = broadcasts_of(self.broadcast, "receiver")[-1]
        self.assertEqual(msg["title"], "Be With Me")
        self.assertIsNotNone(msg["artwork"])

    async def test_same_item_again_does_not_refetch_cover(self):
        self.fetch.return_value = b"\xff\xd8img"
        await self.start_session()
        await self._drain_art()
        await self.pause()
        await self.resume()
        await self._drain_art()
        self.fetch.assert_awaited_once()

    async def test_same_item_refetches_cover_after_failed_fetch(self):
        await self.ev("track_changed", item=spotify_item())
        await self._drain_art()
        self.fetch.return_value = b"\xff\xd8img"
        await self.ev("playback_state", status="playing", is_active=True, item=spotify_item())
        await self._drain_art()
        self.assertEqual(self.fetch.await_count, 2)
        self.assertIsNotNone(app.receiver_state.tracks["spotify"].art)

    async def test_refetch_after_failure_not_blocked_by_older_tracks_fetch(self):
        gate = asyncio.Event()

        async def fetch(url, **kw):
            if url == "https://img/old":
                await gate.wait()
                return b"\xff\xd8old"
            return fetch.result

        fetch.result = None
        self.fetch.side_effect = fetch
        old_cover = [{"url": "https://img/old", "size": "default"}]
        await self.ev("track_changed", item=spotify_item(uri="spotify:track:0", cover=old_cover))
        await self.ev("track_changed", item=spotify_item())
        await asyncio.sleep(0.01)  # this track's fetch fails
        fetch.result = b"\xff\xd8new"
        await self.ev("playback_state", status="playing", is_active=True, item=spotify_item())
        gate.set()
        await self._drain_art()
        self.assertEqual(app.receiver_state.tracks["spotify"].art, b"\xff\xd8new")

    async def test_track_broadcast_only_while_spotify_in_charge(self):
        await self.ev("track_changed", item=spotify_item(title="First"))
        self.assertEqual(broadcasts_of(self.broadcast, "receiver"), [])

    async def test_cover_art_for_stale_track_ignored(self):
        gate = asyncio.Event()

        async def slow_fetch(url, **kw):
            await gate.wait()
            return b"\xff\xd8old"

        self.fetch.side_effect = slow_fetch
        await self.ev("track_changed", item=spotify_item(uri="spotify:track:1"))
        await self.ev("track_changed", item=spotify_item(uri="spotify:track:2", cover=[]))
        gate.set()
        await self._drain_art()
        self.assertIsNone(app.receiver_state.tracks["spotify"].art)

    async def test_new_track_without_cover_clears_old_art(self):
        self.fetch.return_value = b"\xff\xd8img"
        await self.start_session()
        await self._drain_art()
        self.assertIsNotNone(app.receiver_state.tracks["spotify"].art)
        await self.ev("track_changed", item=spotify_item(uri="spotify:track:2", cover=[]))
        self.assertIsNone(app.receiver_state.tracks["spotify"].art)
        self.assertIsNone(broadcasts_of(self.broadcast, "receiver")[-1]["artwork"])

    async def test_cover_art_fetch_failure_is_harmless(self):
        self.fetch.side_effect = RuntimeError("boom")
        await self.ev("device_changed", is_active=True)
        with self.assertLogs(app.log, "ERROR"):
            await self.ev("track_changed", item=spotify_item())
            await self._drain_art()
        self.assertIsNone(app.receiver_state.tracks["spotify"].art)
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "Be With Me")


if __name__ == "__main__":
    unittest.main()
