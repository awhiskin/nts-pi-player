import tempfile
import unittest
from pathlib import Path

from backend import recent


class RecentStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "recent.db"

    def tearDown(self):
        self._tmp.cleanup()

    def _rec(self, path, now, **kw):
        recent.record(
            path,
            kw.get("title", "T"),
            kw.get("artwork", "http://x"),
            kw.get("location", "London"),
            kw.get("genre_ids", ["housetechno-house"]),
            now=now,
            db_path=self.db,
        )

    def _paths(self, now):
        return [l["path"] for l in recent.listens(now=now, db_path=self.db)]

    def test_record_then_listens_round_trips(self):
        self._rec("shows/a/episodes/b", 1000.0)
        self.assertEqual(
            recent.listens(now=1000.0, db_path=self.db),
            [{
                "path": "shows/a/episodes/b",
                "title": "T",
                "artwork": "http://x",
                "location": "London",
                "genre_ids": ["housetechno-house"],
                "listened_at": 1000.0,
            }],
        )

    def test_newest_first(self):
        self._rec("A", 100.0)
        self._rec("B", 200.0)
        self.assertEqual(self._paths(200.0), ["B", "A"])

    def test_replay_moves_to_top_without_duplicate(self):
        self._rec("A", 100.0)
        self._rec("B", 200.0)
        self._rec("A", 300.0)
        rows = recent.listens(now=300.0, db_path=self.db)
        self.assertEqual([r["path"] for r in rows], ["A", "B"])
        self.assertEqual(rows[0]["listened_at"], 300.0)

    def test_older_than_week_pruned(self):
        now = 10_000_000.0
        self._rec("A", now - recent.RETENTION_SECONDS - 1)
        self._rec("B", now - 10)
        self.assertEqual(self._paths(now), ["B"])

    def test_creates_parent_dir(self):
        self.db = Path(self._tmp.name) / "nested" / "dir" / "recent.db"
        self._rec("A", 100.0)
        self.assertEqual(self._paths(100.0), ["A"])

    def test_replay_keeps_known_details_when_new_ones_missing(self):
        self._rec("A", 100.0, title="Real Title", artwork="http://art", genre_ids=["jazz"])
        self._rec("A", 200.0, title="", artwork=None, genre_ids=[])
        row = recent.listens(now=200.0, db_path=self.db)[0]
        self.assertEqual((row["title"], row["artwork"], row["genre_ids"], row["listened_at"]),
                         ("Real Title", "http://art", ["jazz"], 200.0))

    def test_default_db_path_is_patchable(self):
        orig = recent.DB_PATH
        recent.DB_PATH = self.db
        try:
            recent.record("A", "T", None, "", [], now=100.0)
            self.assertEqual([l["path"] for l in recent.listens(now=100.0)], ["A"])
        finally:
            recent.DB_PATH = orig


if __name__ == "__main__":
    unittest.main()
