"""Now Playing must show an episode's title even when the backend never
built the deck it came from, e.g. a UI kept its cached deck across a
backend restart and plays from it, or the queue advances onto an item."""
import asyncio
import unittest
from unittest import mock

from backend import app, receiver

CARD = "episode:shows/courtesy/episodes/courtesy-4th-december-2026"

EPISODE = {
    "name": "dj vodka",
    "show_alias": "courtesy",
    "episode_alias": "courtesy-4th-december-2026",
    "broadcast": "2026-12-04T15:00:00+00:00",
    "location_short": "BLN",
    "location_long": "Berlin",
    "media": {"background_medium_large": "http://img/ml.jpg"},
    "audio_sources": [{"url": "https://soundcloud.com/x"}],
    "genres": [],
}


class PlayMetaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.player = mock.Mock()
        self.player.play = mock.AsyncMock()
        self.player.pid = 123
        self.broadcast = mock.AsyncMock()
        self.episode = mock.Mock(return_value=EPISODE)
        patches = [
            mock.patch.object(app, "player", self.player),
            mock.patch.object(app, "broadcast", self.broadcast),
            mock.patch.object(app, "dimmer", mock.Mock()),
            mock.patch.object(app, "receiver_state", receiver.ReceiverState()),
            mock.patch.object(app, "resolve_play_url", return_value="http://stream"),
            mock.patch.object(app, "_release_receivers_for_nts", mock.AsyncMock(return_value=False)),
            mock.patch.object(app.nts, "episode", self.episode),
            mock.patch.dict(app.now_playing),
            mock.patch.dict(app._card_meta, clear=True),
            mock.patch.dict(app._episode_info, clear=True),
            mock.patch.dict(app._episode_audio, clear=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    async def _settle(self):
        # Let the background lookup task run to completion.
        for _ in range(20):
            await asyncio.sleep(0)
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def test_unknown_episode_gets_title_from_nts(self):
        await app._handle_play(CARD)
        await self._settle()
        self.episode.assert_called_once_with("shows/courtesy/episodes/courtesy-4th-december-2026")
        self.assertEqual(app.now_playing["title"], "dj vodka")
        self.assertEqual(app.now_playing["subtitle"], "2026-12-04 · BLN")
        self.assertEqual(app.now_playing["artwork"], "http://img/ml.jpg")
        self.assertEqual(app._card_meta[CARD]["title"], "dj vodka")
        last = [c.args[0] for c in self.broadcast.await_args_list if c.args[0].get("type") == "now_playing"][-1]
        self.assertEqual(last["title"], "dj vodka")

    async def test_known_episode_does_not_fetch(self):
        app._card_meta[CARD] = {"title": "Known", "subtitle": "s", "artwork": None}
        await app._handle_play(CARD)
        await self._settle()
        self.episode.assert_not_called()
        self.assertEqual(app.now_playing["title"], "Known")

    async def test_lookup_after_switching_away_does_not_overwrite(self):
        gate = asyncio.Event()

        def slow_episode(path):
            return EPISODE

        async def slow_fetch(func, *args):
            if func is app.nts.episode:
                await gate.wait()
            return func(*args)

        self.episode.side_effect = slow_episode
        with mock.patch.object(app.asyncio, "to_thread", slow_fetch):
            await app._handle_play(CARD)
            app._card_meta["episode:other"] = {"title": "Other", "subtitle": "", "artwork": None}
            await app._handle_play("episode:other")
            gate.set()
            await self._settle()
        self.assertEqual(app.now_playing["title"], "Other")
        # Still remembered for next time.
        self.assertEqual(app._card_meta[CARD]["title"], "dj vodka")

    async def test_lookup_failure_leaves_playback_alone(self):
        self.episode.side_effect = RuntimeError("nts down")
        await app._handle_play(CARD)
        await self._settle()
        self.player.play.assert_awaited_once_with("http://stream")
        self.assertEqual(app.now_playing["title"], "")

    async def test_live_cards_never_fetch(self):
        await app._handle_play("mixtape:poolside")
        await self._settle()
        self.episode.assert_not_called()


if __name__ == "__main__":
    unittest.main()
