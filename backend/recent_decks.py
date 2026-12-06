"""Turn stored listens into the RECENT LISTENS deck card lists.

Pure functions — no I/O — so the grouping rules are easy to test. Two
layouts, picked by NTS_RECENT_GROUPING:

  genre            recent → recent:genre:<gid> → recent:sub:<subid>
                   (plus recent:genre:<gid>:all for every episode in a genre)
  none (default)   recent → episodes

Episodes carry NTS genre ids in two spellings: collection items use
"genres-housetechno-house", search results "housetechno-house". Both
are mapped against the /genres taxonomy. Listens that map to no genre
(unknown ids, no genres, or the taxonomy is unavailable) go in an
"Other" list at the end of the root, so the page never claims there's
nothing when there is.
"""

from datetime import datetime, timedelta
from typing import Optional

GROUPING_GENRE = "genre"
GROUPING_NONE = "none"

ROOT = "recent"
_GENRE_PREFIX = "recent:genre:"
_SUB_PREFIX = "recent:sub:"
_ALL_SUFFIX = ":all"
OTHER = "recent:other"

EMPTY_CARD = {
    "id": "recent-empty",
    "label": "Nothing yet",
    "subtitle": "Episodes you play show up here",
    "kind": "info",
}

# Same shapes as app._back_card / app._back_to_top_card; both UIs strip them.
_BACK = {"id": "back", "label": "Back", "kind": "back"}
_BACK_TO_TOP = {"id": "back-to-top", "label": "Back to Top", "kind": "back-to-top"}


def grouping_from_env(value: Optional[str]) -> str:
    if (value or "").strip().lower() == GROUPING_GENRE:
        return GROUPING_GENRE
    return GROUPING_NONE


def is_recent_deck(deck_id: Optional[str]) -> bool:
    return bool(deck_id) and (deck_id == ROOT or deck_id.startswith(ROOT + ":"))


def episode_card(listen: dict, now: datetime) -> dict:
    when = datetime.fromtimestamp(listen["listened_at"], tz=now.tzinfo)
    day = "today" if when.date() == now.date() else when.strftime("%a")
    parts = [f"Listened {day}"]
    if listen.get("location"):
        parts.append(listen["location"])
    return {
        "id": f"episode:{listen['path']}",
        "label": listen.get("title") or "Episode",
        "subtitle": " · ".join(parts),
        "artwork": listen.get("artwork"),
        "kind": "play",
    }


def _index(taxonomy: dict) -> tuple[dict, dict]:
    """genres: gid -> name; subs: subid -> (gid, sub name)."""
    genres: dict[str, str] = {}
    subs: dict[str, tuple[str, str]] = {}
    for g in (taxonomy or {}).get("results") or []:
        gid = g.get("id")
        if not gid:
            continue
        genres[gid] = g.get("name") or gid
        for s in g.get("subgenres") or []:
            sid = s.get("id")
            if sid:
                subs[sid] = (gid, s.get("name") or sid)
    return genres, subs


def _normalise(raw: str) -> str:
    return raw[len("genres-"):] if raw.startswith("genres-") else raw


class _Groups:
    """Listens bucketed by genre and subgenre, each bucket newest first
    (inherits the input order, which recent.listens() gives newest first)."""

    def __init__(self, listens: list[dict], taxonomy: dict):
        self.genre_names, sub_index = _index(taxonomy)
        self.sub_names = {sid: name for sid, (_, name) in sub_index.items()}
        self.by_genre: dict[str, list[dict]] = {}
        self.by_sub: dict[str, list[dict]] = {}
        self.subs_of: dict[str, list[str]] = {}
        self.other: list[dict] = []
        ordered = sorted(listens, key=lambda l: l["listened_at"], reverse=True)
        for l in ordered:
            seen_genres: set[str] = set()
            seen_subs: set[str] = set()
            for raw in l.get("genre_ids") or []:
                nid = _normalise(str(raw))
                if nid in sub_index:
                    gid, _ = sub_index[nid]
                    if nid not in seen_subs:
                        seen_subs.add(nid)
                        self.by_sub.setdefault(nid, []).append(l)
                        subs = self.subs_of.setdefault(gid, [])
                        if nid not in subs:
                            subs.append(nid)
                elif nid in self.genre_names:
                    gid = nid
                else:
                    continue
                if gid not in seen_genres:
                    seen_genres.add(gid)
                    self.by_genre.setdefault(gid, []).append(l)
            if not seen_genres:
                self.other.append(l)

    def _order(self, keys, buckets, names) -> list[str]:
        # Newest member listen first; ties alphabetical by display name.
        return sorted(
            keys,
            key=lambda k: (-buckets[k][0]["listened_at"], (names.get(k) or k).lower()),
        )

    def genres(self) -> list[str]:
        return self._order(self.by_genre.keys(), self.by_genre, self.genre_names)

    def subgenres(self, gid: str) -> list[str]:
        return self._order(self.subs_of.get(gid, []), self.by_sub, self.sub_names)


def _content(deck_id: str, listens: list[dict], taxonomy: dict, grouping: str, now: datetime) -> list[dict]:
    if grouping == GROUPING_NONE:
        if deck_id != ROOT:
            return []
        ordered = sorted(listens, key=lambda l: l["listened_at"], reverse=True)
        return [episode_card(l, now) for l in ordered]

    groups = _Groups(listens, taxonomy)
    if deck_id == ROOT:
        cards = [
            {
                "id": f"enter:{_GENRE_PREFIX}{gid}",
                "label": groups.genre_names[gid],
                "kind": "enter-deck",
                "deck": f"{_GENRE_PREFIX}{gid}",
            }
            for gid in groups.genres()
        ]
        if groups.other:
            cards.append({"id": f"enter:{OTHER}", "label": "Other", "kind": "enter-deck", "deck": OTHER})
        return cards
    if deck_id == OTHER:
        return [episode_card(l, now) for l in groups.other]
    if deck_id.startswith(_GENRE_PREFIX) and deck_id.endswith(_ALL_SUFFIX):
        gid = deck_id[len(_GENRE_PREFIX):-len(_ALL_SUFFIX)]
        return [episode_card(l, now) for l in groups.by_genre.get(gid, [])]
    if deck_id.startswith(_GENRE_PREFIX):
        gid = deck_id[len(_GENRE_PREFIX):]
        if gid not in groups.by_genre:
            return []
        cards = [{
            "id": f"enter:{deck_id}{_ALL_SUFFIX}",
            "label": f"All {groups.genre_names[gid]}",
            "kind": "enter-deck",
            "deck": f"{deck_id}{_ALL_SUFFIX}",
        }]
        for sid in groups.subgenres(gid):
            cards.append({
                "id": f"enter:{_SUB_PREFIX}{sid}",
                "label": groups.sub_names[sid],
                "kind": "enter-deck",
                "deck": f"{_SUB_PREFIX}{sid}",
            })
        return cards
    if deck_id.startswith(_SUB_PREFIX):
        sid = deck_id[len(_SUB_PREFIX):]
        return [episode_card(l, now) for l in groups.by_sub.get(sid, [])]
    return []


def build(deck_id: str, listens: list[dict], taxonomy: dict, grouping: str, now: datetime) -> dict:
    content = _content(deck_id, listens, taxonomy, grouping, now) or [dict(EMPTY_CARD)]
    return {"deck_id": deck_id, "cards": [dict(_BACK), *content, dict(_BACK_TO_TOP)]}


def all_deck_ids(listens: list[dict], taxonomy: dict, grouping: str) -> list[str]:
    """Every deck id build() has non-empty content for, root first."""
    out = [ROOT]
    if grouping == GROUPING_NONE:
        return out
    groups = _Groups(listens, taxonomy)
    for gid in groups.genres():
        out.append(f"{_GENRE_PREFIX}{gid}")
        out.append(f"{_GENRE_PREFIX}{gid}{_ALL_SUFFIX}")
        for sid in groups.subgenres(gid):
            out.append(f"{_SUB_PREFIX}{sid}")
    if groups.other:
        out.append(OTHER)
    return out


def seconds_until_refresh(listens: list[dict], now: datetime, retention_seconds: float) -> float:
    """When the decks next change without a new listen: local midnight
    ("Listened today" becomes a weekday) or the oldest listen ageing out,
    whichever is sooner. One second past it, so the change has happened."""
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    wait = (midnight - now).total_seconds()
    if listens:
        oldest = min(l["listened_at"] for l in listens)
        wait = min(wait, oldest + retention_seconds - now.timestamp())
    return max(0.0, wait) + 1.0
