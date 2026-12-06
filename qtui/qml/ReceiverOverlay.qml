import QtQuick
import "."

// Full-screen notice while the Pi is an AirPlay speaker (Store.receiver,
// from the backend's `receiver` message). Laid out like Now Playing:
// cover art full-bleed under a scrim, text bottom-left. The Pi isn't
// interactive while this is up: the backend stops forwarding encoder
// input, and this swallows any pointer input.
Item {
    id: root
    // http://host:port of the backend, for the cover-art URL.
    property string backendBase: ""
    property real vmin: Math.min(width, height) / 100
    readonly property var rx: Store.receiver
    readonly property bool active: !!rx.source
    readonly property bool hasTrack: !!rx.title
    readonly property string sourceLabel: rx.source === "airplay" ? "AIRPLAY" : String(rx.source || "").toUpperCase()

    opacity: active ? 1 : 0
    visible: opacity > 0
    Behavior on opacity { NumberAnimation { duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }

    MouseArea {
        anchors.fill: parent
        acceptedButtons: Qt.AllButtons
        hoverEnabled: true
        onWheel: (wheel) => wheel.accepted = true
    }

    Rectangle { anchors.fill: parent; color: Theme.ink }
    PatternBg { anchors.fill: parent; visible: !art.hasImage }
    ArtImage {
        id: art
        anchors.fill: parent
        source: root.active && root.rx.artwork ? root.backendBase + root.rx.artwork : ""
    }
    Rectangle { anchors.fill: parent; color: "black"; opacity: Theme.scrim }

    Column {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.margins: 28
        spacing: 0

        // AIRPLAY · ANDREW'S IPHONE once there's a track; on its own
        // before that (the client name is the headline then).
        Eyebrow {
            // Not when the headline is already just "AIRPLAY".
            status: (root.hasTrack || root.rx.client) ? root.sourceLabel : ""
            location: root.hasTrack ? (root.rx.client || "") : ""
        }
        Item { width: 1; height: 24; visible: root.hasTrack || !!root.rx.client }

        Text {
            width: parent.width
            x: -px * 0.04
            text: (root.hasTrack ? root.rx.title : (root.rx.client || root.sourceLabel)).toUpperCase()
            font.family: Theme.display
            font.weight: Font.Black
            readonly property real px: Theme.clampV(64, 13, 90, root.vmin)
            font.pixelSize: px
            font.letterSpacing: -0.045 * px
            lineHeight: 0.86
            // Sender-supplied text: never let Qt treat it as rich text.
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            maximumLineCount: 3
            elide: Text.ElideRight
            color: Theme.paper
        }
        Text {
            topPadding: 10
            width: parent.width
            visible: text !== ""
            textFormat: Text.PlainText
            text: [root.rx.artist, root.rx.album].filter(s => !!s).join(" — ").toUpperCase()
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
