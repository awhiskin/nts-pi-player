import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import app, nts, recent
from tests.test_recent_decks import TAXONOMY

PATH = "shows/a/episodes/b"
CARD = f"episode:{PATH}"


class AppRecentTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        patches = [
            mock.patch.object(recent, "DB_PATH", Path(self._tmp.name) / "recent.db"),
            mock.patch.object(app, "broadcast", mock.AsyncMock()),
            mock.patch.object(nts, "genres", return_value=TAXONOMY),
            mock.patch.object(nts, "episode", side_effect=AssertionError("unexpected fetch")),
            mock.patch.dict(app._episode_info, clear=True),
            mock.patch.dict(app._card_meta, clear=True),
            mock.patch.dict(app._episode_audio, clear=True),
            mock.patch.dict(app.now_playing),
            mock.patch.object(app, "_recent_served_ids", set()),
            mock.patch.object(app, "broadcast_explore_deck", mock.AsyncMock()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)

    def _seed(self):
        app._card_meta[CARD] = {"title": "Show w/ Host", "subtitle": "", "artwork": "http://art"}
        app._episode_info[PATH] = {"location": "London", "genre_ids": ["housetechno-house"]}

    @staticmethod
    async def _drain():
        for _ in range(20):
            await asyncio.sleep(0)

    def test_episode_card_captures_genres_and_location(self):
        app._episode_card({
            "article": {"path": "/" + PATH},
            "title": "Show",
            "location": "Paris",
            "genres": [{"id": "housetechno-house", "name": "House"}, {"name": "no id"}],
            "audio_sources": [{"url": "https://soundcloud.com/x"}],
        })
        self.assertEqual(app._episode_info[PATH], {"location": "Paris", "genre_ids": ["housetechno-house"]})

    def test_collection_item_keeps_genres(self):
        item = app._normalize_collection_item({
            "show_alias": "a", "episode_alias": "b", "name": "Show",
            "genres": [{"id": "genres-housetechno-house", "value": "House"}],
        })
        app._episode_card(item)
        self.assertEqual(app._episode_info[PATH]["genre_ids"], ["genres-housetechno-house"])

    def test_record_listen_stores_and_broadcasts(self):
        self._seed()
        asyncio.run(app._record_listen(CARD))
        rows = recent.listens()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Show w/ Host")
        self.assertEqual(rows[0]["artwork"], "http://art")
        self.assertEqual(rows[0]["location"], "London")
        sent = [c.args[0] for c in app.broadcast.await_args_list]
        self.assertIn("recent", [m.get("deck_id") for m in sent])
        self.assertTrue(all(m["type"] == "deck_data" and m["offset"] == 0 for m in sent))

    def test_record_listen_fetches_episode_on_cache_miss(self):
        app._card_meta[CARD] = {"title": "Show", "subtitle": "", "artwork": None}
        nts.episode.side_effect = None
        nts.episode.return_value = {"genres": [{"id": "jazz-spiritual"}], "location_long": "Paris"}
        asyncio.run(app._record_listen(CARD))
        row = recent.listens()[0]
        self.assertEqual(row["genre_ids"], ["jazz-spiritual"])
        self.assertEqual(row["location"], "Paris")

    def test_record_listen_survives_fetch_failure(self):
        app._card_meta[CARD] = {"title": "Show", "subtitle": "", "artwork": None}
        nts.episode.side_effect = OSError("offline")
        asyncio.run(app._record_listen(CARD))
        self.assertEqual(recent.listens()[0]["genre_ids"], [])

    def _event(self, card_kind, event):
        self._seed()
        app.now_playing.update({"state": "loading", "card_kind": card_kind, "card_id": CARD if card_kind == "episode" else "channel-1"})

        async def go():
            with mock.patch.object(app, "push_now_playing", mock.AsyncMock()):
                await app.on_mpv_event(event)
                await self._drain()
        asyncio.run(go())

    def test_failed_play_not_recorded(self):
        self._event("episode", {"event": "end-file", "reason": "error"})
        self.assertEqual(recent.listens(), [])

    def test_file_loaded_records_episode(self):
        self._event("episode", {"event": "file-loaded"})
        self.assertEqual([r["path"] for r in recent.listens()], [PATH])

    def test_file_loaded_does_not_record_live(self):
        self._event("live", {"event": "file-loaded"})
        self.assertEqual(recent.listens(), [])

    def test_build_deck_routes_recent(self):
        self.assertEqual(app.build_deck("recent")["deck_id"], "recent")

    def test_recent_deck_primes_play_metadata(self):
        self._seed()
        asyncio.run(app._record_listen(CARD))
        app._card_meta.clear()
        app._episode_info.clear()
        with mock.patch.object(app, "RECENT_GROUPING", "none"):
            deck = app.build_deck("recent")
        self.assertIn(CARD, [c["id"] for c in deck["cards"]])
        self.assertEqual(app._card_meta[CARD]["title"], "Show w/ Host")
        self.assertEqual(app._episode_info[PATH]["genre_ids"], ["housetechno-house"])

    def test_recent_deck_does_not_clobber_existing_subtitle(self):
        self._seed()
        app._card_meta[CARD]["subtitle"] = "2026-12-05 · LDN"
        asyncio.run(app._record_listen(CARD))
        with mock.patch.object(app, "RECENT_GROUPING", "none"):
            app.build_deck("recent")
        self.assertEqual(app._card_meta[CARD]["subtitle"], "2026-12-05 · LDN")

    @mock.patch.object(app, "RECENT_GROUPING", "genre")
    def test_broadcast_resends_decks_that_emptied(self):
        self._seed()
        asyncio.run(app._record_listen(CARD))
        app.broadcast.reset_mock()
        with mock.patch.object(recent, "listens", return_value=[]):
            asyncio.run(app.broadcast_recent_decks())
        sent = {c.args[0]["deck_id"]: c.args[0] for c in app.broadcast.await_args_list}
        self.assertIn("recent:sub:housetechno-house", sent)
        cards = sent["recent:sub:housetechno-house"]["cards"]
        self.assertEqual([c["id"] for c in cards if c["kind"] not in ("back", "back-to-top")], ["recent-empty"])

    def test_requested_deck_is_resent_later(self):
        app.build_deck("recent:sub:jazz-spiritual")
        asyncio.run(app.broadcast_recent_decks())
        self.assertIn("recent:sub:jazz-spiritual", [c.args[0]["deck_id"] for c in app.broadcast.await_args_list])

    def test_record_listen_without_meta_uses_fetched_title_and_art(self):
        nts.episode.side_effect = None
        nts.episode.return_value = {"name": "Fetched Show", "media": {"background_medium_large": "http://fa"},
                                    "genres": [{"id": "jazz-spiritual"}], "location_long": "Paris"}
        asyncio.run(app._record_listen(CARD))
        row = recent.listens()[0]
        self.assertEqual((row["title"], row["artwork"]), ("Fetched Show", "http://fa"))

    def test_failed_fetch_not_cached(self):
        nts.episode.side_effect = OSError("offline")
        asyncio.run(app._record_listen(CARD))
        self.assertNotIn(PATH, app._episode_info)

    def test_resolve_play_url_fetch_primes_episode_info(self):
        nts.episode.side_effect = None
        nts.episode.return_value = {"name": "Show", "audio_sources": [{"url": "https://sc/x"}],
                                    "genres": [{"id": "jazz-spiritual"}], "location_long": "Paris",
                                    "media": {"background_medium_large": "http://fa"}}
        with mock.patch.object(app.resolver, "resolve", return_value="https://stream"):
            self.assertEqual(app.resolve_play_url(CARD), "https://stream")
        self.assertEqual(app._episode_info[PATH], {"location": "Paris", "genre_ids": ["jazz-spiritual"],
                                                   "title": "Show", "artwork": "http://fa"})
        self.assertEqual(nts.episode.call_count, 1)
        asyncio.run(app._record_listen(CARD))
        self.assertEqual(nts.episode.call_count, 1)  # no second fetch

    def _explore_offline(self):
        return [
            mock.patch.object(nts, "mixtapes", return_value={"results": []}),
            mock.patch.object(nts, "collection", return_value={"results": []}),
            mock.patch.object(nts, "moods", return_value={"results": []}),
        ]

    def test_explore_deck_ends_with_genres_and_recent_cards(self):
        self._seed()
        asyncio.run(app._record_listen(CARD))
        with self._explore_offline()[0], self._explore_offline()[1], self._explore_offline()[2]:
            cards = app._build_explore_deck()["cards"]
        self.assertEqual([c["id"] for c in cards[-2:]], ["enter:genres", "enter:recent"])
        genres, rec = cards[-2:]
        self.assertEqual((genres["kind"], genres["deck"], genres["label"]), ("enter-deck", "genres", "Genres"))
        self.assertEqual((rec["kind"], rec["deck"], rec["label"]), ("enter-deck", "recent", "Recent Listens"))
        self.assertEqual(rec["artwork"], "http://art")  # newest listen's artwork

    def test_explore_recent_card_without_listens_has_no_artwork(self):
        with self._explore_offline()[0], self._explore_offline()[1], self._explore_offline()[2]:
            cards = app._build_explore_deck()["cards"]
        self.assertIsNone(cards[-1]["artwork"])

    def test_new_listen_refreshes_explore_deck(self):
        self._seed()
        asyncio.run(app._record_listen(CARD))
        app.broadcast_explore_deck.assert_awaited()


if __name__ == "__main__":
    unittest.main()
