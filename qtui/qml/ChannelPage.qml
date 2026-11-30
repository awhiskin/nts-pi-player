import QtQuick
import "."

// CHANNEL 1 / CHANNEL 2 top page — one live card, full-bleed.
Item {
    id: root
    property string channelId: "channel-1"
    property real vmin: Math.min(width, height) / 100
    readonly property var card: {
        Store.rev
        const cards = Store.cards("live") || []
        for (let i = 0; i < cards.length; i++) if (cards[i].id === channelId) return cards[i]
        return null
    }
    readonly property var ts: Store.titleAndSub(card ? (card.subtitle || "Loading…") : "Loading…", "")

    ArtImage {
        anchors.fill: parent
        source: root.card && root.card.artwork ? root.card.artwork : ""
        scale: 1.03
    }
    Rectangle { anchors.fill: parent; color: "black"; opacity: Theme.scrim }
    Prefetch {
        urls: root.card && root.card.next_artwork ? [root.card.next_artwork] : []
        decodeWidth: Math.max(root.width, root.height)
    }

    Column {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.leftMargin: 32; anchors.rightMargin: 32; anchors.bottomMargin: 24

        Eyebrow {
            status: root.card ? (root.card.label || "") : ""
            timeRange: root.card ? (root.card.time_range || "") : ""
            location: root.card ? (root.card.location || "") : ""
            showPip: true
            pulsing: true
        }
        Item { width: 1; height: 10 }
        Text {
            width: parent.width
            x: -px * 0.04
            text: root.ts.main
            font.family: Theme.display
            font.weight: Font.Black
            readonly property real px: Theme.clampV(36, 7, 56, root.vmin)
            font.pixelSize: px
            font.letterSpacing: -0.035 * px
            lineHeight: 0.86
            wrapMode: Text.WordWrap
            color: Theme.paper
        }
        Text {
            topPadding: 6
            width: parent.width
            text: root.ts.sub
            font.family: Theme.display
            font.weight: Font.DemiBold
            readonly property real px: Theme.clampV(14, 2.4, 18, root.vmin)
            font.pixelSize: px
            font.letterSpacing: -0.01 * px
            elide: Text.ElideRight
            color: Theme.paperDim
        }
    }
}
