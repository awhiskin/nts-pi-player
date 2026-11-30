import QtQuick
import "."

// EXPLORE — two stacked banner cards sliced from the shared explore deck.
Item {
    id: root
    property int sliceStart: 0
    property int sliceEnd: 2
    property int focused: 0
    property real vmin: Math.min(width, height) / 100
    readonly property var cards: {
        Store.rev
        const all = Store.cards("explore")
        return all ? all.slice(sliceStart, sliceEnd) : null
    }

    LoadingState { anchors.fill: parent; visible: root.cards === null }

    Column {
        anchors.fill: parent
        visible: root.cards !== null
        Repeater {
            model: root.cards ? root.cards.length : 0
            delegate: Item {
                id: banner
                required property int index
                readonly property var card: root.cards[index]
                readonly property bool on: index === root.focused
                width: root.width
                height: root.height / Math.max(1, root.cards.length)
                clip: true

                PatternBg { anchors.fill: parent; tile: 160 }
                ArtImage {
                    anchors.fill: parent
                    source: banner.card.artwork || ""
                    decodeWidth: Math.max(root.width, root.height)
                    scale: banner.on ? 1.03 : 1
                    Behavior on scale { NumberAnimation { duration: 800 } }
                }
                Rectangle { anchors.fill: parent; color: "black"; opacity: 0.6 }
                Column {
                    anchors.left: parent.left; anchors.right: parent.right; anchors.bottom: parent.bottom
                    anchors.leftMargin: 32; anchors.rightMargin: 32; anchors.bottomMargin: 24
                    Text {
                        text: (banner.card.label || "").toUpperCase()
                        font.family: Theme.display
                        font.weight: Font.Black
                        readonly property real px: banner.on ? 64 : 52
                        font.pixelSize: px
                        font.letterSpacing: (banner.on ? -0.05 : -0.04) * px
                        lineHeight: 1
                        color: Theme.paper
                        Behavior on font.pixelSize { NumberAnimation { duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
                    }
                    Text {
                        topPadding: 10
                        visible: text !== ""
                        text: (banner.card.subtitle || "").toUpperCase()
                        font.family: Theme.display
                        font.weight: Font.DemiBold
                        readonly property real px: Theme.clampV(14, 2.4, 18, root.vmin)
                        font.pixelSize: px
                        font.letterSpacing: -0.01 * px
                        color: Theme.paperStrong
                    }
                }
                // filter: brightness(0.55) on unfocused banners
                Rectangle {
                    anchors.fill: parent; color: "black"
                    opacity: banner.on ? 0 : 0.45
                    Behavior on opacity { NumberAnimation { duration: 320 } }
                }
            }
        }
    }
}
