"""Spotify Soloist item fixtures (field paths from
docs/superpowers/specs/2026-12-06-spotify-soloist-design.md)."""

from typing import Optional


def _named(name: str) -> dict:
    return {"decorations": {"identity": {"name": name}}}


def spotify_item(
    title: str = "Be With Me",
    artists: tuple = ("A", "B"),
    album: str = "Album",
    uri: str = "spotify:track:1",
    cover: Optional[list] = None,
) -> dict:
    if cover is None:
        cover = [
            {"url": "https://img/small", "size": "small"},
            {"url": "https://img/default", "size": "default"},
            {"url": "https://img/large", "size": "large"},
        ]
    return {
        "uri": uri,
        "decorations": {
            "identity": {"name": title},
            "creators": [{"entity": _named(a)} for a in artists],
            "parent": {"entity": _named(album)},
            "visual_identity": {"cover": cover},
        },
    }
