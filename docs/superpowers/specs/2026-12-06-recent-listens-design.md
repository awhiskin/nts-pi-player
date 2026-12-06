# Recent Listens — design

## Intent

A quick way to get back to archive episodes listened to in the past week.
It's a new top-level page, "RECENT LISTENS" (working name), placed after
GENRES in both UIs (Chromium kiosk and Qt). An env var chooses between a
grouped layout and a flat one.

## Goals / non-goals

- Goal: record every archive-episode play and keep 7 days of history.
- Goal: two layouts, chosen by an env var.
  - Grouped (default): genre → subgenre → episodes.
  - Flat: episodes only.
- Non-goal: live channels and Infinite Mixtapes. They are continuous
  streams, so they aren't recorded.
- Non-goal: an on-device settings screen. The env var is the only switch.
- Anti-goal: extra NTS API calls just to build this page. Everything comes
  from what was stored at play time.

## Approaches considered

1. **Env-var flag, backend shapes the deck (chosen).** The backend reads
   `NTS_RECENT_GROUPING` (`genre` | `none`, default `genre`) and returns a
   different card list for the `recent` deck. Both UIs render it with the
   existing list page, so neither UI needs to know about the flag. This
   matches how other knobs are set (`NTS_AUDIO_DEVICE`, `NTS_UI_ROTATION`).
2. **Grouped only, plus an "All recent listens" row.** Covers both views
   without a flag. Not chosen: the user wants the flag.
3. **On-device toggle.** No settings UI exists to hang it on, and building
   one is far bigger than this feature.

## Design

### Storage

- SQLite (stdlib `sqlite3`) at `~/.nts-pi-player/recent.db`, next to
  `state.json`.
- One row per episode, keyed by episode path. A replay updates
  `listened_at`, so an episode appears once, at its latest listen.
- Columns: `path`, `title`, `subtitle` (host line, e.g. "W/ MACCA & SPRAOI
  MOR"), `location`, `artwork`, `genre_ids` (JSON list as delivered by NTS),
  `listened_at` (unix seconds).
- Rows older than 7 days are deleted on write and on read. There is no
  background job.

### Recording a play

- In `_handle_play`, when the card is `episode:*`, record the play once
  playback actually starts (`file-loaded`), not on the click. A failed
  resolve shouldn't count as a listen.
- Genres come from the episode data already in hand (collection/search
  items carry `genres`). If they're missing, fall back to the episode
  endpoint the play path already calls when it needs the audio URL. Cache
  whatever was fetched; don't fetch twice.
- Queue auto-advance plays count too. They go through `_handle_play`.

### Genre mapping

- An episode genre id looks like `genres-housetechno-house-balearichouse`.
- Strip the `genres-` prefix to get a subgenre id in the cached taxonomy
  (`nts.genres()`); the parent genre is the subgenre whose id it is.
- Ids that don't match anything are skipped for grouping. They still show
  in flat mode.

### Decks (backend `build_deck`)

- **Grouped**
  - `recent`: one enter-deck card per genre that has listens. Ordered by
    that genre's most recent listen. Labels use the taxonomy names, as on
    GENRES.
  - `recent:genre:<gid>`:
    - first, an "All <Genre>" row, the same pattern as the Genres page;
    - then one card per subgenre with listens, ordered by most recent
      listen.
  - `recent:genre:<gid>:all` and `recent:sub:<subid>`: episode cards.
- **Flat**
  - `recent`: episode cards directly.
- **Episode cards (both modes)**
  - Newest listen first.
  - Same card shape as other episode decks (`_episode_card`-compatible), so
    play, queueing of the rest of the list, and artwork work unchanged.
  - Subtitle: `<host line> · LISTENED <TODAY|weekday> · <location>`. The
    listen date replaces the air date (builder's call; the user hadn't
    decided).
- An episode with several genres/subgenres appears under each of them.
- No pagination. A week of listening is small.

### Freshness

- The recent decks change while the app runs. The UIs must not show a stale
  copy after a new play: re-request `recent*` decks when the page is opened,
  or have the backend push an updated `recent` deck after recording a play.
  The builder picks the mechanism that fits each UI's deck caching.

### UIs

- Add a top page `{ id: "recent", kind: "list", label: "RECENT LISTENS",
  deck: "recent" }` after GENRES in `frontend/carousel.js` `TOP_PAGES` and
  in `qtui/qml/Main.qml`. That means `topPages` plus a new `Slot` with a
  `ListPage`.
- Add a deck label for `recent` in both label maps.
- Empty state (no listens in the past week): a single non-playable row such
  as "NOTHING YET". It must not break cursor or render logic.

### Config

- `NTS_RECENT_GROUPING=genre|none`, read by the backend.
- Document it in the README next to the other `NTS_*` variables. Add a
  commented line to the systemd unit in `scripts/setup.sh`.

## Left to the builder

- The exact SQLite schema and module layout. A new `backend/recent.py`
  is suggested.
- The freshness mechanism (see above).
- Wording of the empty state and the "LISTENED" subtitle.
