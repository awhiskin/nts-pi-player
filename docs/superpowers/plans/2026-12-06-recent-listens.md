# Recent Listens Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a RECENT LISTENS top-level page. It shows archive episodes played in the last 7 days, either grouped (genre → subgenre → episodes) or flat, chosen by `NTS_RECENT_GROUPING`.

**Architecture:**
- `backend/recent.py` stores listens in SQLite.
- `backend/recent_decks.py` is pure functions that turn listens plus the cached genre taxonomy into deck card lists.
- `backend/app.py` does the wiring:
  - records a listen when an episode starts playing;
  - routes `recent*` deck requests;
  - broadcasts every `recent*` deck after each new listen. Both UIs already re-render any deck they receive, so this keeps them fresh with no UI logic.
- The UIs only gain the page entry and a label.

**Tech Stack:** Python 3 stdlib (`sqlite3`, `unittest`), FastAPI backend, vanilla JS (`frontend/`), QML (`qtui/`).

**Spec:** `docs/superpowers/specs/2026-12-06-recent-listens-design.md`

## Global Constraints

- No new dependencies. Tests use stdlib `unittest`, run with `.venv/bin/python -m unittest discover -s tests -v`.
- Retention is 7 days: `RETENTION_SECONDS = 7 * 24 * 3600`.
- DB path: `~/.nts-pi-player/recent.db` (`state.STATE_DIR / "recent.db"`).
- Env var: `NTS_RECENT_GROUPING`, values `genre` | `none`. Anything else, including unset, means `genre`.
- Only `episode:*` card ids are recorded. Live channels and mixtapes never are.
- Deck ids:
  - `recent`
  - `recent:genre:<gid>`
  - `recent:genre:<gid>:all`
  - `recent:sub:<subid>`
- Page label: `RECENT LISTENS`. Deck label: `RECENT LISTENS`.
- Do not commit. The user commits manually (see memory: no auto-commit).

## Review Focus

1. **Episode genre ids come in two formats.** Collection items use `genres-housetechno-house-balearichouse`; search results use `housetechno-house`. Both must map to the same subgenre. Pinned in Task 2 (`test_prefixed_and_bare_ids_map_the_same`).
2. **An episode tagged with a parent genre id** (e.g. `housetechno` rather than a subgenre) must still appear under that genre's "All" list, and must not crash the grouping. Pinned in Task 2 (`test_parent_genre_id_counts_for_genre_only`).
3. **A replayed episode** must appear once, at its newest listen time, not twice. Pinned in Task 1 (`test_replay_moves_to_top_without_duplicate`).
4. **The genre list can't be fetched** (offline at boot, no cached `genres.json`). The grouped page must still render rather than raise. Unmapped listens are simply absent from the groups. Pinned in Task 2 (`test_empty_taxonomy_grouped_shows_empty_state`).
5. **A play that fails to resolve** (state goes to `error`, never `playing`) must not be recorded. Pinned in Task 3 (`test_failed_play_not_recorded`).

---

### Task 1: Listen storage (`backend/recent.py`)

**Files:**
- Create: `backend/recent.py`
- Test: `tests/__init__.py` (empty), `tests/test_recent.py`

**Interfaces:**
- Produces:
  - `RETENTION_SECONDS: int`
  - `DB_PATH: pathlib.Path`
  - `record(path: str, title: str, artwork: Optional[str], location: str, genre_ids: list[str], *, now: Optional[float] = None, db_path: Optional[Path] = None) -> None` (`None` → the module's `DB_PATH`, read at call time so tests can patch it): upsert keyed by `path`, sets `listened_at = now or time.time()`, then prunes.
  - `listens(*, now: Optional[float] = None, db_path: Optional[Path] = None) -> list[dict]`: prunes, then returns rows newest first. Each dict has keys `path, title, artwork, location, genre_ids (list[str]), listened_at (float)`.

- [ ] **Step 1: Write the failing tests** in `tests/test_recent.py`. Each test uses a `tempfile.TemporaryDirectory()` db path.
  - `test_record_then_listens_round_trips`: record one, then `listens()` returns `[{"path": "shows/a/episodes/b", "title": "T", "artwork": "http://x", "location": "London", "genre_ids": ["housetechno-house"], "listened_at": 1000.0}]` (with `now=1000.0` for both calls).
  - `test_newest_first`: record A at 100 and B at 200; the paths returned are `["B", "A"]`.
  - `test_replay_moves_to_top_without_duplicate`: A@100, B@200, A@300; the result is `["A", "B"]`, and A's `listened_at == 300`.
  - `test_older_than_week_pruned`: A at `now - RETENTION_SECONDS - 1`, B at `now - 10`; `listens(now=now)` returns `["B"]`.
  - `test_creates_parent_dir`: a db path inside a not-yet-existing subdirectory works.
- [ ] **Step 2: Run** `.venv/bin/python -m unittest tests.test_recent -v`. Expected: ImportError / FAIL.
- [ ] **Step 3: Implement `backend/recent.py`.**
  - Open a short-lived `sqlite3.connect(db_path)` per call; no shared connection, since it's called from `asyncio.to_thread`.
  - `CREATE TABLE IF NOT EXISTS listens (path TEXT PRIMARY KEY, title TEXT, artwork TEXT, location TEXT, genre_ids TEXT, listened_at REAL)`. `genre_ids` holds JSON.
  - Upsert with `INSERT ... ON CONFLICT(path) DO UPDATE`.
  - Prune with `DELETE WHERE listened_at < now - RETENTION_SECONDS`.
  - `mkdir(parents=True, exist_ok=True)` on the parent dir.
- [ ] **Step 4: Run** the same command. Expected: 5 tests OK.

### Task 2: Deck building (`backend/recent_decks.py`)

**Files:**
- Create: `backend/recent_decks.py`
- Test: `tests/test_recent_decks.py`

**Interfaces:**
- Consumes: listen dicts as produced by `recent.listens()` (Task 1). The taxonomy has the `nts.genres()` shape: `{"results": [{"id", "name", "subgenres": [{"id", "name"}]}]}`.
- Produces:
  - `GROUPING_GENRE = "genre"`, `GROUPING_NONE = "none"`.
  - `grouping_from_env(value: Optional[str]) -> str`.
  - `is_recent_deck(deck_id: Optional[str]) -> bool`: true for `"recent"` or anything starting with `"recent:"`.
  - `build(deck_id: str, listens: list[dict], taxonomy: dict, grouping: str, now: datetime) -> dict`: returns `{"deck_id": deck_id, "cards": [back, *content, back_to_top]}`. The wrapper cards are `{"id": "back", "label": "Back", "kind": "back"}` and `{"id": "back-to-top", "label": "Back to Top", "kind": "back-to-top"}`, matching `app._back_card`/`_back_to_top_card`; duplicate the two dicts here rather than importing `app`. An unknown `recent:*` deck id gives `content = [EMPTY_CARD]`.
  - `all_deck_ids(listens: list[dict], taxonomy: dict, grouping: str) -> list[str]`: every deck id `build` can produce non-empty content for, starting with `"recent"`.
  - `EMPTY_CARD = {"id": "recent-empty", "label": "Nothing yet", "subtitle": "Episodes you play show up here", "kind": "info"}`.
  - `episode_card(listen: dict, now: datetime) -> dict`: returns `{"id": "episode:<path>", "label": title, "subtitle": "Listened today · London" | "Listened Tue · London", "artwork", "kind": "play"}`. Leave out the location segment when it's empty. "today" means the same local date as `now`; otherwise use `strftime("%a")`.

**Grouping rules (decided here):**
- Normalise each raw genre id by stripping an optional leading `genres-`.
- A normalised id equal to a subgenre id maps to (parent genre, that subgenre).
- One equal to a genre id maps to (that genre, no subgenre).
- Anything else is ignored for grouping.
- An episode contributes to a genre or subgenre at most once, even if it has two tags under it.
- Genres and subgenres are ordered by their newest member listen (descending). Ties go alphabetical by name.
- Episodes inside any list are newest listen first.
- `recent` (grouped): one card per genre with ≥1 listen, `{"id": "enter:recent:genre:<gid>", "label": genre name, "kind": "enter-deck", "deck": "recent:genre:<gid>"}`.
- `recent:genre:<gid>`:
  - first, `{"id": "enter:recent:genre:<gid>:all", "label": "All <genre name>", "kind": "enter-deck", "deck": "recent:genre:<gid>:all"}`;
  - then per subgenre, `{"id": "enter:recent:sub:<subid>", "label": sub name, "kind": "enter-deck", "deck": "recent:sub:<subid>"}`.
- `recent` (flat): episode cards for all listens.
- Empty content anywhere → `[EMPTY_CARD]`.

- [ ] **Step 1: Write the failing tests** with a small fixture taxonomy:
  - `housetechno` / "house / techno", with subs `housetechno-house` "House" and `housetechno-house-balearichouse` "Balearic House".
  - `jazz` / "jazz", with sub `jazz-spiritual` "Spiritual Jazz".

  Tests:
  - `test_grouping_from_env`: `None`, `""`, `"bogus"`, `"genre"` all give `"genre"`; `"none"` and `" NONE "` give `"none"`.
  - `test_flat_lists_episodes_newest_first`: two listens; `recent` content is two `play` cards, newest first.
  - `test_grouped_root_lists_genres_by_recency`: a jazz listen @200 and a house listen @100; content ids are `["enter:recent:genre:jazz", "enter:recent:genre:housetechno"]`.
  - `test_genre_deck_has_all_row_first_then_subs`.
  - `test_prefixed_and_bare_ids_map_the_same`: `genres-housetechno-house-balearichouse` and `housetechno-house-balearichouse` both land in `recent:sub:housetechno-house-balearichouse`.
  - `test_parent_genre_id_counts_for_genre_only`: a listen tagged `housetechno` appears in `recent:genre:housetechno:all`, and no subgenre row is created for it.
  - `test_multi_genre_episode_appears_under_each`.
  - `test_empty_taxonomy_grouped_shows_empty_state`: `taxonomy={}`, so `recent` content is `[EMPTY_CARD]`.
  - `test_no_listens_shows_empty_state`: both groupings.
  - `test_episode_subtitle`: "Listened today · London" for the same day; `"Listened " + weekday` for 2 days earlier; no trailing " · " when location is empty.
  - `test_all_deck_ids_grouped`: includes `recent`, `recent:genre:housetechno`, `recent:genre:housetechno:all`, `recent:sub:housetechno-house`.
  - `test_is_recent_deck`: `"recent"` and `"recent:sub:x"` true; `"genres"` and `None` false.
- [ ] **Step 2: Run** `.venv/bin/python -m unittest tests.test_recent_decks -v`. Expected: FAIL.
- [ ] **Step 3: Implement `backend/recent_decks.py`** per the interfaces and rules above.
- [ ] **Step 4: Run** the same command. Expected: all OK.

### Task 3: Backend wiring (`backend/app.py`) + config docs

**Files:**
- Modify: `backend/app.py`
- Modify: `README.md` (env var note near the `NTS_AUDIO_DEVICE` section, ~line 178–190); `scripts/setup.sh` (commented `# Environment=NTS_RECENT_GROUPING=none` line after the `Environment=PATH=` line, ~line 77).
- Test: `tests/test_app_recent.py`

**Interfaces:**
- Consumes: `recent.record`, `recent.listens` (Task 1); `recent_decks.*` (Task 2).
- Produces (in `app.py`):
  - `RECENT_GROUPING: str = recent_decks.grouping_from_env(os.getenv("NTS_RECENT_GROUPING"))`.
  - `_episode_info: dict[str, dict]`: path → `{"location": str, "genre_ids": list[str]}`.
  - `async _record_listen(card_id: str) -> None`.
  - `async broadcast_recent_decks() -> None`.
  - `_build_recent_deck(deck_id: str) -> dict`.

**Changes:**
- `_normalize_collection_item`: pass `"genres": r.get("genres") or []` through.
- `_episode_card`: when `path` is set, store `_episode_info[path] = {"location": r.get("location") or "", "genre_ids": [g["id"] for g in r.get("genres") or [] if g.get("id")]}`.
- `on_mpv_event`, in the existing `file-loaded`/`playback-restart` branch: inside the `state != "playing"` transition, if `now_playing["card_kind"] == "episode"`, call `asyncio.create_task(_record_listen(now_playing["card_id"]))`.
- `_record_listen`:
  - `path = card_id[len("episode:"):]`.
  - Info comes from `_episode_info`. On a miss, fetch `nts.episode(path)` via `asyncio.to_thread`, take `genres` ids and `location_long or location_short`, and cache the result into `_episode_info`. On exception, record with empty genres.
  - Title and artwork come from `_card_meta[card_id]`.
  - Then `await asyncio.to_thread(recent.record, ...)`, then `await broadcast_recent_decks()`.
  - Wrap everything in `try/except Exception: log` so it never breaks playback.
- `_build_recent_deck`:
  - load listens (`recent.listens()`) and the taxonomy (`nts.genres()` in try/except → `{}`);
  - `recent_decks.build(...)` with `datetime.now().astimezone()`;
  - for each `play` card, call `_remember_meta(card)` and fill `_episode_info[path]` from the listen, so that playing from Recent shows its title/artwork and re-records correctly.
- `build_deck`: before the final unknown-deck return, add `if recent_decks.is_recent_deck(deck_id): return _build_recent_deck(deck_id)`.
- `broadcast_recent_decks`: in a thread, compute `all_deck_ids`, build each, then `broadcast({"type": "deck_data", "offset": 0, **deck})` for each.

- [ ] **Step 1: Write the failing tests** in `tests/test_app_recent.py`. Each test patches `backend.recent.DB_PATH` to a temp file; patches `backend.app.broadcast` with an `AsyncMock`; patches `backend.nts.genres` to the fixture taxonomy; and runs async code with `asyncio.run`.
  - `test_episode_card_captures_genres_and_location`: `_episode_card` on a search-shaped row stores `_episode_info`.
  - `test_record_listen_stores_and_broadcasts`: seed `_card_meta`/`_episode_info`, run `_record_listen("episode:shows/a/episodes/b")`; `recent.listens()` has one row, and `broadcast` was awaited with a `deck_id == "recent"` message.
  - `test_record_listen_fetches_episode_on_cache_miss`: patch `backend.nts.episode` to return `{"genres": [{"id": "jazz-spiritual"}], "location_long": "Paris"}`; the row's `genre_ids == ["jazz-spiritual"]`.
  - `test_failed_play_not_recorded`: set `now_playing` to the loading state with `card_kind="episode"`, run `on_mpv_event({"event": "end-file", "reason": "error"})`; `recent.listens()` is empty.
  - `test_file_loaded_records_episode_not_live`: the `file-loaded` event with `card_kind="episode"` records; with `card_kind="live"` it does not (drain tasks with `await asyncio.sleep(0)` a few times inside the `asyncio.run` coroutine).
  - `test_build_deck_routes_recent`: `build_deck("recent")["deck_id"] == "recent"`.
- [ ] **Step 2: Run** `.venv/bin/python -m unittest tests.test_app_recent -v`. Expected: FAIL.
- [ ] **Step 3: Implement the changes above.** Add the README paragraph: `NTS_RECENT_GROUPING` — `genre` (default) groups Recent Listens by genre → subgenre; `none` shows one newest-first list. History lives in `~/.nts-pi-player/recent.db` and keeps 7 days.
- [ ] **Step 4: Run** the full suite, `.venv/bin/python -m unittest discover -s tests -v`. Expected: all OK.

### Task 4: UI page entries (both UIs)

**Files:**
- Modify: `frontend/carousel.js` (`TOP_PAGES` ~line 29–44, `DECK_LABELS` ~line 46–54)
- Modify: `qtui/qml/Main.qml` (`topPages` ~line 32–39; new `Slot` after slot 5, ~line 462)
- Modify: `qtui/qml/Store.qml` (`deckLabels` ~line 29–33)

**Changes:**
- `TOP_PAGES` / `topPages`: append `{ id: "recent", kind: "list", label: "RECENT LISTENS", deck: "recent" }` after `genres`.
- `DECK_LABELS` / `deckLabels`: add `recent: "RECENT LISTENS"`.
- Qt: add `Slot { slot: 6; ListPage { anchors.fill: parent; deckId: "recent"; title: "RECENT LISTENS"; subtitle: ""; focused: win.cursorFor("recent") } }`.
  - Check whether anything else in `Main.qml` hard-codes the page count (e.g. `pages.height`, or the chrome-bar dot count) and extend it if so.
  - Do the same check for the dot indicator in `carousel.js`.
- The `info` kind needs no handling: both UIs' `triggerCard` ignore unknown kinds, and neither strikes it through (only `unplayable` is).

- [ ] **Step 1: Make the edits.**
- [ ] **Step 2: Verify the backend serves the deck.**
  - Start the dev server per README (`.venv/bin/uvicorn backend.app:app --port 8000`).
  - Open `http://localhost:8000/`.
  - Scroll to the last page: it shows RECENT LISTENS with the "NOTHING YET" row, and the page dots show 7.
- [ ] **Step 3: Verify the grouped flow.**
  - Play a Latest episode until it starts; Recent Listens updates without a reload.
  - Drill genre → subgenre → episode; long-press backs out level by level.
  - Pressing the episode plays it.
- [ ] **Step 4: Verify the flat flow.** Restart with `NTS_RECENT_GROUPING=none`; the page lists episodes directly.
- [ ] **Step 5: Qt UI smoke check** if PySide6 is available locally (`qtui/run.sh`): the same page exists at the end and renders. If it can't run locally, say so in the report.
