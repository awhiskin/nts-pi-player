import asyncio
import unittest
from unittest import mock

from backend import app, receiver


def broadcasts_of(bmock, type_):
    return [c.args[0] for c in bmock.await_args_list if c.args[0].get("type") == type_]


BUSY = {
    "stage": "load",
    "message": "Device or resource busy",
    "uri": "spotify:track:1",
    "context_uri": "spotify:album:2",
}


class AppSpotifyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.player = mock.Mock()
        self.player.stop = mock.AsyncMock()
        self.player.play = mock.AsyncMock()
        self.broadcast = mock.AsyncMock()
        self.dimmer = mock.Mock()
        self.drop = mock.AsyncMock(return_value=True)
        self.wait_free = mock.AsyncMock(return_value=True)
        self.owner = mock.Mock(return_value=None)
        self.spotify = mock.Mock()
        for name in ("stop", "pause", "play"):
            setattr(self.spotify, name, mock.AsyncMock(return_value=True))
        self.spotify.has_session = mock.AsyncMock(return_value=False)
        self.spotify.status = mock.AsyncMock(return_value=None)
        self.fetch = mock.AsyncMock(return_value=None)
        patches = [
            mock.patch.object(app, "player", self.player),
            mock.patch.object(app, "broadcast", self.broadcast),
            mock.patch.object(app, "dimmer", self.dimmer),
            mock.patch.object(app, "drop_airplay_session", self.drop),
            mock.patch.object(app, "wait_dac_free", self.wait_free),
            mock.patch.object(app, "dac_owner_name", self.owner),
            mock.patch.object(app, "spotify", self.spotify),
            mock.patch.object(app, "fetch_bytes", self.fetch),
            mock.patch.object(app, "receiver_state", receiver.ReceiverState()),
            mock.patch.object(app, "_spotify_reloaded_generation", None),
            mock.patch.object(app, "_spotify_art_tasks", set()),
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
        # Inside the loop: `active` now leaves a backstop armed.
        app._cancel_receiver_pause_end()

    async def _drain_art(self):
        while app._spotify_art_tasks:
            await asyncio.gather(*list(app._spotify_art_tasks))

    async def test_active_begins_spotify_and_stops_nts(self):
        await app._handle_play("channel-1")
        app.now_playing["state"] = "playing"
        await app.on_spotify_event("active", {})
        self.player.stop.assert_awaited()
        self.assertEqual(app.receiver_state.source, "spotify")
        self.assertEqual(app.now_playing["state"], "idle")
        self.assertEqual(
            self.wait_free.await_args.kwargs.get("allow"), frozenset({"go-librespot"})
        )

    async def test_playing_after_backstop_relocks(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.on_spotify_event("playing", {})
            await app.on_spotify_event("paused", {})
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)
            await app.on_spotify_event("playing", {})
            self.assertEqual(app.receiver_state.source, "spotify")

    async def test_paused_then_playing_cancels_backstop(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.05):
            await app.on_spotify_event("active", {})
            await app.on_spotify_event("paused", {})
            await app.on_spotify_event("playing", {})
            await asyncio.sleep(0.1)
            self.assertEqual(app.receiver_state.source, "spotify")

    async def test_pause_ignored_when_spotify_not_in_charge(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.receiver_begin("airplay")
            await app.on_spotify_event("stopped", {})
            await asyncio.sleep(0.05)
            self.assertEqual(app.receiver_state.source, "airplay")

    async def test_inactive_ends_and_clears(self):
        await app.on_spotify_event("active", {})
        await app.on_spotify_event("metadata", {"name": "Song", "uri": "spotify:track:1"})
        await app.on_spotify_event("inactive", {})
        self.assertIsNone(app.receiver_state.source)
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "")
        self.assertIsNone(broadcasts_of(self.broadcast, "receiver")[-1]["source"])

    async def test_busy_load_error_reloads_once(self):
        await app.on_spotify_event("playback_error", dict(BUSY))
        self.spotify.play.assert_awaited_once_with(
            "spotify:album:2", skip_to_uri="spotify:track:1"
        )
        self.assertEqual(app.receiver_state.source, "spotify")
        await app.on_spotify_event("playback_error", dict(BUSY))
        self.spotify.play.assert_awaited_once()

    async def test_busy_load_error_uses_buffer_uris_when_event_has_none(self):
        # go-librespot sends context_uri with will_play/playing, not metadata.
        await app.on_spotify_event(
            "will_play", {"uri": "spotify:track:9", "context_uri": "spotify:playlist:8"}
        )
        await app.on_spotify_event("metadata", {"name": "Song", "uri": "spotify:track:9"})
        await app.on_spotify_event(
            "playback_error", {"stage": "load", "message": "device busy"}
        )
        self.spotify.play.assert_awaited_once_with(
            "spotify:playlist:8", skip_to_uri="spotify:track:9"
        )

    async def test_non_busy_error_ignored(self):
        await app.on_spotify_event(
            "playback_error", {"stage": "load", "message": "track unavailable"}
        )
        self.spotify.play.assert_not_awaited()
        self.assertIsNone(app.receiver_state.source)
        self.player.stop.assert_not_awaited()

    async def test_stale_spotify_reload_skipped_after_airplay_takes_over(self):
        gate = asyncio.Event()

        async def slow_free(card, **kw):
            await gate.wait()
            return True

        self.wait_free.side_effect = slow_free
        task = asyncio.create_task(app.on_spotify_event("playback_error", dict(BUSY)))
        await asyncio.sleep(0.01)
        self.assertEqual(app.receiver_state.source, "spotify")
        airplay = asyncio.create_task(app.receiver_begin("airplay"))
        await asyncio.sleep(0.01)
        gate.set()
        await asyncio.gather(task, airplay)
        self.spotify.play.assert_not_awaited()
        self.assertEqual(app.receiver_state.source, "airplay")

    async def test_metadata_broadcast_only_while_spotify_in_charge(self):
        await app.on_spotify_event("metadata", {"name": "First"})
        self.assertEqual(broadcasts_of(self.broadcast, "receiver"), [])
        await app.on_spotify_event("active", {})
        self.broadcast.reset_mock()
        await app.on_spotify_event(
            "metadata", {"name": "Second", "artist_names": ["A", "B"]}
        )
        msgs = broadcasts_of(self.broadcast, "receiver")
        self.assertEqual(msgs[-1]["title"], "Second")
        self.assertEqual(msgs[-1]["artist"], "A, B")

    async def test_cover_art_fetched_and_served(self):
        self.fetch.return_value = b"\xff\xd8img"
        await app.on_spotify_event("active", {})
        self.broadcast.reset_mock()
        await app.on_spotify_event(
            "metadata",
            {"name": "Song", "uri": "spotify:track:1", "album_cover_url": "http://img/1"},
        )
        await self._drain_art()
        self.fetch.assert_awaited_once()
        self.assertEqual(self.fetch.await_args.args[0], "http://img/1")
        resp = app.receiver_artwork()
        self.assertEqual(resp.body, b"\xff\xd8img")
        self.assertEqual(resp.media_type, "image/jpeg")
        self.assertIsNotNone(broadcasts_of(self.broadcast, "receiver")[-1]["artwork"])

    async def test_cover_art_for_stale_track_ignored(self):
        gate = asyncio.Event()

        async def slow_fetch(url, **kw):
            await gate.wait()
            return b"\xff\xd8old"

        self.fetch.side_effect = slow_fetch
        await app.on_spotify_event(
            "metadata",
            {"name": "One", "uri": "spotify:track:1", "album_cover_url": "http://img/1"},
        )
        await app.on_spotify_event("metadata", {"name": "Two", "uri": "spotify:track:2"})
        gate.set()
        await self._drain_art()
        self.assertIsNone(app.receiver_state.tracks["spotify"].art)

    async def test_new_track_without_cover_clears_old_art(self):
        self.fetch.return_value = b"\xff\xd8img"
        await app.on_spotify_event("active", {})
        await app.on_spotify_event(
            "metadata",
            {"name": "A", "uri": "spotify:track:1", "album_cover_url": "http://img/1"},
        )
        await self._drain_art()
        self.assertIsNotNone(app.receiver_state.tracks["spotify"].art)
        await app.on_spotify_event("metadata", {"name": "B", "uri": "spotify:track:2"})
        self.assertIsNone(app.receiver_state.tracks["spotify"].art)
        self.assertIsNone(app.receiver_state.message()["artwork"])
        self.assertIsNone(broadcasts_of(self.broadcast, "receiver")[-1]["artwork"])

    async def test_resume_after_backstop_keeps_title(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.on_spotify_event("metadata", {"name": "T", "uri": "spotify:track:1"})
            await app.on_spotify_event("playing", {})
            await app.on_spotify_event("paused", {})
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)
            await app.on_spotify_event("playing", {})
            self.assertEqual(app.receiver_state.source, "spotify")
            self.assertEqual(app.receiver_state.message()["title"], "T")

    async def test_cover_art_fetch_failure_is_harmless(self):
        self.fetch.side_effect = RuntimeError("boom")
        await app.on_spotify_event("active", {})
        with self.assertLogs(app.log, "ERROR"):
            await app.on_spotify_event(
                "metadata",
                {"name": "Song", "uri": "spotify:track:1", "album_cover_url": "http://img/1"},
            )
            await self._drain_art()
        self.assertIsNone(app.receiver_state.tracks["spotify"].art)
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "Song")

    async def test_connect_sync_begins_when_playing(self):
        self.spotify.status.return_value = {
            "paused": False,
            "stopped": False,
            "track": {"name": "T"},
        }
        await app.on_spotify_connect()
        self.assertEqual(app.receiver_state.source, "spotify")
        self.assertEqual(app.receiver_state.message()["title"], "T")

    async def test_connect_sync_paused_only_loads_metadata(self):
        self.spotify.status.return_value = {
            "paused": True,
            "stopped": False,
            "track": {"name": "T"},
        }
        await app.on_spotify_connect()
        self.assertIsNone(app.receiver_state.source)
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "T")
        self.player.stop.assert_not_awaited()

    async def test_connect_sync_no_session_does_nothing(self):
        await app.on_spotify_connect()
        self.assertIsNone(app.receiver_state.source)
        self.broadcast.assert_not_awaited()


    async def test_connect_sync_stores_top_level_context_uri(self):
        self.spotify.status.return_value = {
            "paused": False,
            "stopped": False,
            "context_uri": "spotify:album:5",
            "track": {"name": "T", "uri": "spotify:track:4"},
        }
        await app.on_spotify_connect()
        self.assertEqual(
            app.receiver_state.tracks["spotify"].context_uri, "spotify:album:5"
        )

    async def test_connect_sync_no_session_ends_spotify_in_charge(self):
        await app.on_spotify_event("playing", {})
        await app.on_spotify_event("metadata", {"name": "T", "uri": "spotify:track:1"})
        self.spotify.status.return_value = None
        await app.on_spotify_connect()
        self.assertIsNone(app.receiver_state.source)
        self.assertEqual(app.receiver_state.tracks["spotify"].title, "")
        self.assertIsNone(broadcasts_of(self.broadcast, "receiver")[-1]["source"])

    async def test_connect_sync_paused_arms_backstop_when_spotify_in_charge(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.on_spotify_event("playing", {})
            self.spotify.status.return_value = {
                "paused": True,
                "stopped": False,
                "track": {"name": "T"},
            }
            await app.on_spotify_connect()
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)

    async def test_disconnect_arms_backstop_when_spotify_in_charge(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.on_spotify_event("playing", {})
            await app.on_spotify_disconnect()
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)

    async def test_disconnect_ignored_when_spotify_not_in_charge(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.receiver_begin("airplay")
            await app.on_spotify_disconnect()
            await asyncio.sleep(0.05)
            self.assertEqual(app.receiver_state.source, "airplay")

    async def test_active_alone_hands_back_after_backstop(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.on_spotify_event("active", {})
            self.assertEqual(app.receiver_state.source, "spotify")
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)

    async def test_active_then_will_play_keeps_spotify(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.on_spotify_event("active", {})
            await app.on_spotify_event("will_play", {})
            await asyncio.sleep(0.05)
            self.assertEqual(app.receiver_state.source, "spotify")

    async def test_active_then_non_busy_error_hands_back(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.on_spotify_event("active", {})
            await app.on_spotify_event(
                "playback_error", {"stage": "load", "message": "restricted"}
            )
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)

    async def test_busy_reload_then_playing_keeps_spotify(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.on_spotify_event("active", {})
            await app.on_spotify_event("playback_error", dict(BUSY))
            self.spotify.play.assert_awaited_once()
            await app.on_spotify_event("playing", {})
            await asyncio.sleep(0.05)
            self.assertEqual(app.receiver_state.source, "spotify")

    async def test_busy_reload_that_never_plays_hands_back(self):
        with mock.patch.object(app, "RECEIVER_PAUSE_END_SECONDS", 0.01):
            await app.on_spotify_event("active", {})
            await app.on_spotify_event("playback_error", dict(BUSY))
            await app.on_spotify_event("playback_error", dict(BUSY))
            await asyncio.sleep(0.05)
            self.assertIsNone(app.receiver_state.source)


if __name__ == "__main__":
    unittest.main()
