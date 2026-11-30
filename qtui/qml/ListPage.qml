import QtQuick
import "."

// List page — top-level GENRES and every drilled-in deck. Fixed-centre
// focus model: the focused row's title sits on the accent marker at the
// vertical centre and the list slides under it.
//
// Unlike the DOM version, ListView only instantiates the rows that are
// on screen (plus a small buffer), so a 120-episode deck costs the same
// as a 10-item one.
Item {
    id: root
    property string deckId: ""
    property string title: ""
    property string subtitle: ""
    property int focused: 0
    // Drilled-in decks show a "LOADING MORE…" row when more pages exist.
    property bool showLoadingMore: false
    property real vmin: Math.min(width, height) / 100

    readonly property bool loaded: _loaded
    property bool _loaded: false
    readonly property int count: _contentCount
    property int _contentCount: 0

    // Bumped only when *this* deck changes. Store.rev would re-run these
    // bindings whenever any deck got a page (every LATEST page refreshed
    // GENRES and every other open list too).
    property int _rev: 0

    // Artwork follows the cursor only once it settles. A fast spin through
    // LATEST would otherwise request and decode every row's artwork (and its
    // prefetch neighbours) on the way past. Dropped requests are cancelled
    // because nothing references them any more.
    readonly property int artSettleMs: 220
    property int settledFocus: 0
    onFocusedChanged: settleTimer.restart()
    Timer {
        id: settleTimer
        interval: root.artSettleMs
        onTriggered: root.settledFocus = root.focused
    }

    function _cardAt(i) {
        const cards = Store.cards(deckId)
        return cards && i >= 0 && i < cards.length ? cards[i] : null
    }

    readonly property var settledCard: { _rev; return _cardAt(settledFocus) }

    ListModel { id: rows }

    function _row(card) {
        const parts = Store.listRowParts(card)
        return {
            cid: card.id || "", kind: card.kind || "",
            main: parts.main, meta: parts.meta,
            artwork: card.artwork || ""
        }
    }

    function _syncLoadingMore() {
        const meta = Store.deckMeta[deckId]
        const want = showLoadingMore && !!(meta && meta.hasMore)
        const last = rows.count ? rows.get(rows.count - 1) : null
        const has = !!(last && last.kind === "loading-more")
        if (want && !has) rows.append({ cid: "__loading_more__", kind: "loading-more", main: "LOADING MORE…", meta: "", artwork: "" })
        else if (!want && has) rows.remove(rows.count - 1)
    }

    function rebuild() {
        const cards = Store.cards(deckId)
        rows.clear()
        _contentCount = 0
        if (!cards) { _loaded = false; return }
        // One batched insert rather than one model signal per row.
        rows.append(cards.map(_row))
        _contentCount = cards.length
        // First paint: show artwork straight away, no settle delay.
        settleTimer.stop()
        settledFocus = focused
        _syncLoadingMore()
        _loaded = true
        _bindCurrent()
        fadeIn.restart()
    }

    function append(cards) {
        const last = rows.count ? rows.get(rows.count - 1) : null
        if (last && last.kind === "loading-more") rows.remove(rows.count - 1)
        if (cards.length) rows.append(cards.map(_row))
        _contentCount += cards.length
        _syncLoadingMore()
    }

    // StrictlyEnforceRange lets ListView pick its own currentIndex while
    // the model is being (re)populated, which breaks a plain binding.
    // Re-assert the cursor binding after every rebuild.
    function _bindCurrent() {
        list.currentIndex = Qt.binding(() => Math.min(root.focused, Math.max(0, root._contentCount - 1)))
    }

    Connections {
        target: Store
        function onDeckUpdated(id, offset, cards) {
            if (id !== root.deckId) return
            root._rev++
            if (offset === 0 || !root._loaded) root.rebuild()
            else root.append(cards)
        }
    }
    Component.onCompleted: rebuild()

    // ── background ───────────────────────────────────────────
    PatternBg { anchors.fill: parent }
    ArtImage {
        id: bg
        anchors.fill: parent
        source: root.settledCard && root.settledCard.artwork ? root.settledCard.artwork : ""
    }
    Rectangle {
        anchors.fill: parent; color: "black"
        opacity: bg.hasImage ? Theme.listScrim : Theme.scrim
    }
    // Neighbouring artwork around where the cursor came to rest, so the
    // next step or two is a cache hit.
    Prefetch {
        urls: {
            root._rev
            const cards = Store.cards(root.deckId) || []
            const out = []
            for (let d = -2; d <= 3; d++) {
                const c = cards[root.settledFocus + d]
                if (d !== 0 && c && c.artwork) out.push(c.artwork)
            }
            return out
        }
    }

    LoadingState {
        anchors.fill: parent
        visible: !root._loaded
        label: "LOADING " + root.title
    }

    Item {
        id: fg
        anchors.fill: parent
        visible: root._loaded
        NumberAnimation on opacity { id: fadeIn; from: 0; to: 1; duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut }

        Column {
            x: Theme.pagePadX
            y: 36 + 18
            Text {
                text: root.title
                font.family: Theme.display
                font.weight: Font.Black
                readonly property real px: Theme.clampV(36, 7, 56, root.vmin)
                font.pixelSize: px
                font.letterSpacing: -0.04 * px
                lineHeight: 0.9
                color: Theme.paper
            }
            Text {
                visible: root.subtitle !== ""
                topPadding: 8
                text: root.subtitle
                font.family: Theme.display
                font.weight: Font.DemiBold
                readonly property real px: Theme.clampV(14, 2.4, 18, root.vmin)
                font.pixelSize: px
                font.letterSpacing: -0.01 * px
                color: Theme.paperDim
            }
        }

        ListView {
            id: list
            anchors.fill: parent
            anchors.topMargin: 150
            anchors.bottomMargin: 24
            clip: true
            interactive: false
            model: rows
            currentIndex: Math.min(root.focused, Math.max(0, root._contentCount - 1))
            // Keep the focused row's title centre on the marker.
            highlightRangeMode: ListView.StrictlyEnforceRange
            preferredHighlightBegin: height / 2 - (Theme.rowPadYOn + Theme.titleHOn / 2)
            preferredHighlightEnd: preferredHighlightBegin + Theme.rowPadYOn * 2 + Theme.titleHOn
            highlightMoveDuration: 180
            highlightMoveVelocity: -1
            highlightFollowsCurrentItem: true
            cacheBuffer: 200
            reuseItems: false

            delegate: Item {
                id: row
                required property int index
                required property string kind
                required property string main
                required property string meta
                readonly property bool on: index === list.currentIndex && kind !== "loading-more"
                readonly property int dist: Math.abs(index - list.currentIndex)
                readonly property bool hasMeta: meta !== ""
                property real padY: on ? Theme.rowPadYOn : Theme.rowPadY
                property real titleSize: on ? Theme.titleHOn : Theme.titleH
                Behavior on padY { NumberAnimation { duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
                Behavior on titleSize { NumberAnimation { duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }

                width: ListView.view.width
                height: padY * 2 + titleSize + (hasMeta ? Theme.rowGap + Theme.metaH : 0)

                opacity: kind === "loading-more" ? pulse.value
                         : on ? 1 : Math.max(0.18, 0.7 - dist * 0.15)
                Behavior on opacity { enabled: row.kind !== "loading-more"; NumberAnimation { duration: 240 } }

                QtObject { id: pulse; property real value: 0.4 }
                SequentialAnimation {
                    running: row.kind === "loading-more" && row.visible
                    loops: Animation.Infinite
                    NumberAnimation { target: pulse; property: "value"; from: 0.4; to: 0.85; duration: 700; easing.type: Easing.InOutSine }
                    NumberAnimation { target: pulse; property: "value"; from: 0.85; to: 0.4; duration: 700; easing.type: Easing.InOutSine }
                }

                MetaLabel {
                    visible: row.kind !== "loading-more"
                    x: Theme.pagePadX
                    anchors.verticalCenter: name.verticalCenter
                    text: (row.index + 1 < 10 ? "0" : "") + (row.index + 1)
                    color: row.on ? Theme.paper : Theme.paperSoft
                }
                Text {
                    id: name
                    x: row.kind === "loading-more" ? Theme.pagePadX : Theme.pagePadX + 28 + 18
                    y: row.padY
                    width: row.width - x - Theme.pagePadX
                    height: font.pixelSize
                    verticalAlignment: Text.AlignVCenter
                    text: row.main
                    elide: Text.ElideRight
                    font.family: Theme.display
                    font.weight: row.kind === "loading-more" ? Font.DemiBold : Font.ExtraBold
                    readonly property real px: row.titleSize
                    font.pixelSize: px
                    font.letterSpacing: (row.kind === "loading-more" ? 0.04 : row.on ? -0.04 : -0.02) * px
                    font.strikeout: row.kind === "unplayable"
                    color: row.kind === "unplayable" ? Theme.paperSoft
                           : row.kind === "loading-more" ? Theme.paperSoft
                           : row.on ? Theme.paper : Theme.paperDim
                }
                Text {
                    visible: row.hasMeta
                    x: name.x
                    y: name.y + name.height + Theme.rowGap
                    width: name.width
                    height: Theme.metaH
                    verticalAlignment: Text.AlignVCenter
                    text: row.meta
                    elide: Text.ElideRight
                    font.family: Theme.display
                    font.weight: Font.DemiBold
                    font.pixelSize: Theme.metaH
                    font.letterSpacing: 0.04 * Theme.metaH
                    color: row.on ? Theme.paperDim : Theme.paperSoft
                }
            }
        }

        // .list-focus-marker
        Rectangle {
            x: Theme.pagePadX - 42
            y: list.y + list.height / 2 - height / 2
            width: 24; height: 3
            color: Theme.accent
        }
    }
}
