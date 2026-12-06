import unittest
from datetime import datetime, timedelta

from backend import recent_decks as rd

TAXONOMY = {
    "results": [
        {
            "id": "housetechno",
            "name": "house / techno",
            "subgenres": [
                {"id": "housetechno-house", "name": "House"},
                {"id": "housetechno-house-balearichouse", "name": "Balearic House"},
            ],
        },
        {
            "id": "jazz",
            "name": "jazz",
            "subgenres": [{"id": "jazz-spiritual", "name": "Spiritual Jazz"}],
        },
    ]
}

NOW = datetime(2026, 12, 6, 12, 0).astimezone()
T0 = NOW.timestamp()


def listen(path, at, genre_ids=(), location="London", title=None):
    return {
        "path": path,
        "title": title or path,
        "artwork": f"http://art/{path}",
        "location": location,
        "genre_ids": list(genre_ids),
        "listened_at": at,
    }


def content(deck):
    cards = deck["cards"]
    assert cards[0]["kind"] == "back" and cards[-1]["kind"] == "back-to-top"
    return cards[1:-1]


def ids(deck):
    return [c["id"] for c in content(deck)]


def build(deck_id, listens, grouping=rd.GROUPING_GENRE, taxonomy=TAXONOMY):
    deck = rd.build(deck_id, listens, taxonomy, grouping, NOW)
    assert deck["deck_id"] == deck_id
    return deck


class GroupingFromEnvTests(unittest.TestCase):
    def test_grouping_from_env(self):
        for v in ("genre", " GENRE "):
            self.assertEqual(rd.grouping_from_env(v), "genre", v)
        for v in (None, "", "bogus", "none", " NONE "):
            self.assertEqual(rd.grouping_from_env(v), "none", v)

    def test_is_recent_deck(self):
        self.assertTrue(rd.is_recent_deck("recent"))
        self.assertTrue(rd.is_recent_deck("recent:sub:x"))
        self.assertFalse(rd.is_recent_deck("genres"))
        self.assertFalse(rd.is_recent_deck(None))


class FlatTests(unittest.TestCase):
    def test_flat_lists_episodes_newest_first(self):
        ls = [listen("b", T0 - 10, ["jazz-spiritual"]), listen("a", T0 - 100)]
        deck = build("recent", ls, grouping=rd.GROUPING_NONE)
        cards = content(deck)
        self.assertEqual([c["id"] for c in cards], ["episode:b", "episode:a"])
        self.assertTrue(all(c["kind"] == "play" for c in cards))

    def test_no_listens_shows_empty_state(self):
        for g in (rd.GROUPING_GENRE, rd.GROUPING_NONE):
            self.assertEqual(content(build("recent", [], grouping=g)), [rd.EMPTY_CARD])


class GroupedTests(unittest.TestCase):
    def test_grouped_root_lists_genres_by_recency(self):
        ls = [
            listen("j", T0 - 100, ["jazz-spiritual"]),
            listen("h", T0 - 200, ["housetechno-house"]),
        ]
        root = build("recent", ls)
        self.assertEqual(ids(root), ["enter:recent:genre:jazz", "enter:recent:genre:housetechno"])
        first = content(root)[0]
        self.assertEqual(first["kind"], "enter-deck")
        self.assertEqual(first["deck"], "recent:genre:jazz")
        self.assertEqual(first["label"], "jazz")

    def test_genre_deck_has_all_row_first_then_subs(self):
        ls = [
            listen("b", T0 - 100, ["genres-housetechno-house-balearichouse"]),
            listen("h", T0 - 200, ["housetechno-house"]),
        ]
        deck = build("recent:genre:housetechno", ls)
        self.assertEqual(
            ids(deck),
            [
                "enter:recent:genre:housetechno:all",
                "enter:recent:sub:housetechno-house-balearichouse",
                "enter:recent:sub:housetechno-house",
            ],
        )
        all_row = content(deck)[0]
        self.assertEqual(all_row["label"], "All house / techno")
        self.assertEqual(all_row["deck"], "recent:genre:housetechno:all")
        self.assertEqual(content(deck)[1]["label"], "Balearic House")
        self.assertEqual(ids(build("recent:genre:housetechno:all", ls)), ["episode:b", "episode:h"])

    def test_prefixed_and_bare_ids_map_the_same(self):
        ls = [
            listen("a", T0 - 100, ["genres-housetechno-house-balearichouse"]),
            listen("b", T0 - 200, ["housetechno-house-balearichouse"]),
        ]
        deck = build("recent:sub:housetechno-house-balearichouse", ls)
        self.assertEqual(ids(deck), ["episode:a", "episode:b"])

    def test_parent_genre_id_counts_for_genre_only(self):
        ls = [listen("p", T0 - 100, ["housetechno"])]
        self.assertEqual(ids(build("recent", ls)), ["enter:recent:genre:housetechno"])
        self.assertEqual(ids(build("recent:genre:housetechno", ls)), ["enter:recent:genre:housetechno:all"])
        self.assertEqual(ids(build("recent:genre:housetechno:all", ls)), ["episode:p"])

    def test_multi_genre_episode_appears_under_each(self):
        ls = [listen("m", T0 - 100, ["jazz-spiritual", "housetechno-house", "genres-housetechno-house"])]
        self.assertEqual(
            ids(build("recent", ls)),
            ["enter:recent:genre:housetechno", "enter:recent:genre:jazz"],  # tie → alphabetical
        )
        self.assertEqual(ids(build("recent:sub:jazz-spiritual", ls)), ["episode:m"])
        # Two tags for the same subgenre still yield one row.
        self.assertEqual(ids(build("recent:sub:housetechno-house", ls)), ["episode:m"])
        self.assertEqual(ids(build("recent:genre:housetechno:all", ls)), ["episode:m"])

    def test_ungroupable_listens_go_to_other(self):
        ls = [
            listen("g", T0 - 50, ["jazz-spiritual"]),
            listen("u", T0 - 100, ["genres-made-up"]),
            listen("n", T0 - 200, []),
        ]
        root = content(build("recent", ls))
        self.assertEqual([c["id"] for c in root], ["enter:recent:genre:jazz", "enter:recent:other"])
        self.assertEqual(root[-1]["label"], "Other")
        self.assertEqual(root[-1]["deck"], "recent:other")
        self.assertEqual(ids(build("recent:other", ls)), ["episode:u", "episode:n"])
        self.assertEqual(ids(build("recent", ls, grouping=rd.GROUPING_NONE)), ["episode:g", "episode:u", "episode:n"])

    def test_empty_taxonomy_grouped_still_lists_listens(self):
        ls = [listen("h", T0 - 100, ["housetechno-house"])]
        self.assertEqual(ids(build("recent", ls, taxonomy={})), ["enter:recent:other"])
        self.assertEqual(ids(build("recent:other", ls, taxonomy={})), ["episode:h"])

    def test_unknown_recent_deck_is_empty(self):
        ls = [listen("h", T0 - 100, ["housetechno-house"])]
        self.assertEqual(content(build("recent:sub:nope", ls)), [rd.EMPTY_CARD])

    def test_all_deck_ids_grouped(self):
        ls = [listen("h", T0 - 100, ["housetechno-house"])]
        got = rd.all_deck_ids(ls, TAXONOMY, rd.GROUPING_GENRE)
        self.assertEqual(got[0], "recent")
        for d in ("recent:genre:housetechno", "recent:genre:housetechno:all", "recent:sub:housetechno-house"):
            self.assertIn(d, got)
        self.assertEqual(rd.all_deck_ids(ls, TAXONOMY, rd.GROUPING_NONE), ["recent"])

    def test_all_deck_ids_includes_other(self):
        ls = [listen("u", T0 - 100, ["made-up"])]
        self.assertIn("recent:other", rd.all_deck_ids(ls, TAXONOMY, rd.GROUPING_GENRE))

    def test_seconds_until_refresh_next_midnight(self):
        tomorrow = (NOW + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertAlmostEqual(rd.seconds_until_refresh([], NOW, 7 * 86400), (tomorrow - NOW).total_seconds() + 1, delta=0.01)

    def test_seconds_until_refresh_oldest_expiry(self):
        ls = [listen("new", T0 - 10), listen("old", T0 - 7 * 86400 + 60)]
        self.assertAlmostEqual(rd.seconds_until_refresh(ls, NOW, 7 * 86400), 61, delta=0.01)


class EpisodeCardTests(unittest.TestCase):
    def test_episode_subtitle(self):
        card = rd.episode_card(listen("a", T0 - 60), NOW)
        self.assertEqual(card["subtitle"], "Listened today · London")
        self.assertEqual(card["id"], "episode:a")
        self.assertEqual(card["kind"], "play")
        self.assertEqual(card["artwork"], "http://art/a")
        two_days = NOW - timedelta(days=2)
        card = rd.episode_card(listen("a", two_days.timestamp()), NOW)
        self.assertEqual(card["subtitle"], "Listened " + two_days.strftime("%a") + " · London")
        card = rd.episode_card(listen("a", T0 - 60, location=""), NOW)
        self.assertEqual(card["subtitle"], "Listened today")


if __name__ == "__main__":
    unittest.main()
