pragma Singleton
import QtQuick

// Client-side mirror of backend state (decks + now_playing) plus the
// text helpers from carousel.js. The backend stays the source of truth;
// this is just what the UI last heard.
QtObject {
    id: store

    property var np: ({
        state: "idle", title: "", subtitle: "", artwork: null,
        elapsed: null, duration: null, volume: 60, paused: false,
        card_kind: "", card_id: null, time_range: "", location: "",
        is_live: false
    })

    // AirPlay receiver state (backend `receiver` message). source is null
    // while NTS is in charge, "airplay" while the Pi is a speaker.
    property var receiver: ({
        source: null, client: "", title: "", artist: "", album: "", artwork: null
    })

    // deck_id -> array of visible cards (back / back-to-top filtered out)
    property var decks: ({})
    // deck_id -> { hasMore, nextOffset, pending }
    property var deckMeta: ({})
    // deck_id -> human label for drilled-in sub-decks
    property var deckTitles: ({})
    // Bumped on every deck mutation so bindings can depend on it.
    property int rev: 0

    // offset === 0 → full replace; otherwise `cards` were appended.
    signal deckUpdated(string deckId, int offset, var cards)

    readonly property var deckLabels: ({
        "live": "LIVE", "mixtapes": "MIXTAPES", "moods": "MOODS",
        "nts-picks": "NTS PICKS", "latest": "LATEST", "genres": "GENRES",
        "explore": "EXPLORE", "recent": "RECENT LISTENS"
    })

    function cards(deckId) {
        return decks[deckId] || null
    }

    function deckLabel(deckId) {
        if (deckLabels[deckId]) return deckLabels[deckId]
        if (deckTitles[deckId]) return deckTitles[deckId].toUpperCase()
        return String(deckId).toUpperCase()
    }

    function ingestDeck(msg) {
        const deckId = msg.deck_id
        const offset = msg.offset || 0
        const incoming = (msg.cards || []).filter(c => c.kind !== "back" && c.kind !== "back-to-top")
        if (offset === 0) {
            decks[deckId] = incoming
            deckMeta[deckId] = { hasMore: !!msg.has_more, nextOffset: incoming.length, pending: false }
        } else {
            const existing = decks[deckId]
            const meta = deckMeta[deckId]
            if (!existing || !meta || meta.nextOffset !== offset) return
            for (let i = 0; i < incoming.length; i++) existing.push(incoming[i])
            meta.hasMore = !!msg.has_more
            meta.nextOffset += incoming.length
            meta.pending = false
        }
        rev++
        deckUpdated(deckId, offset, incoming)
    }

    // ── text helpers (ported from carousel.js) ──────────────────
    function decodeEntities(s) {
        if (!s) return ""
        return String(s)
            .replace(/&#x([0-9a-f]+);/gi, (m, h) => String.fromCodePoint(parseInt(h, 16)))
            .replace(/&#(\d+);/g, (m, d) => String.fromCodePoint(parseInt(d, 10)))
            .replace(/&quot;/g, '"').replace(/&apos;/g, "'")
            .replace(/&lt;/g, "<").replace(/&gt;/g, ">")
            .replace(/&nbsp;/g, " ").replace(/&amp;/g, "&")
    }

    // "Soup To Nuts w/ John Gómez" → { main: "Soup To Nuts", with: "w/ John Gómez" }
    function splitTitleOnWith(raw) {
        if (!raw) return { main: "", with: "" }
        const m = raw.match(/^(.+?)\s+(w\/.*)$/i)
        if (!m) return { main: raw, with: "" }
        return { main: m[1].trim(), with: m[2].trim() }
    }

    // Title + secondary line for NP / channel cards.
    function titleAndSub(rawTitle, fallbackSub) {
        const split = splitTitleOnWith(decodeEntities(rawTitle || ""))
        const sub = split.with.toUpperCase() || decodeEntities(fallbackSub || "").toUpperCase()
        return { main: split.main.toUpperCase(), sub: sub || " " }
    }

    // List rows: show name on top, "w/ Host · subtitle" meta line below.
    function listRowParts(card) {
        const split = splitTitleOnWith(decodeEntities(card.label || ""))
        const subtitle = decodeEntities(card.subtitle || "").trim()
        const segments = []
        if (split.with) segments.push(split.with)
        if (subtitle) segments.push(subtitle)
        return { main: split.main.toUpperCase(), meta: segments.join(" · ").toUpperCase() }
    }

    function formatElapsed(s) {
        if (s === null || s === undefined) return "—"
        const m = Math.floor(s / 60)
        const r = Math.floor(s % 60)
        return m + ":" + (r < 10 ? "0" : "") + r
    }
}
