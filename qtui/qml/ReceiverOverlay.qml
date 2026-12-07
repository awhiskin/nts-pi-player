import QtQuick
import "."

// Full-screen notice while the Pi is an AirPlay or Spotify speaker
// (Store.receiver, from the backend's `receiver` message). Laid out like
// Now Playing: cover art full-bleed under a scrim, text bottom-left. The
// backend doesn't forward encoder input while this is up (for Spotify it
// turns the knob into volume and pause/play itself), and this swallows
// any pointer input. Spotify's volume shows in a bar, like NTS's, when it
// changes.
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

    // Spotify's volume (null otherwise). The bar shows when it changes
    // while the overlay is up, not when the overlay first appears.
    readonly property var volume: rx.volume
    property var shownVolume: null
    onVolumeChanged: {
        const changed = active && shownVolume !== null && volume !== null && volume !== shownVolume
        shownVolume = active ? volume : null
        if (changed) volumeBar.peek()
    }
    onActiveChanged: if (!active) { shownVolume = null; volumeBar.shown = false }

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
        // before that (the client name is the headline then). Never
        // "SPOTIFY": its mark in the top bar says so already.
        Eyebrow {
            id: eyebrow
            // Not when the headline is already just "AIRPLAY".
            status: (root.hasTrack || root.rx.client) && root.rx.source !== "spotify" ? root.sourceLabel : ""
            location: root.hasTrack ? (root.rx.client || "") : ""
        }
        Item { width: 1; height: 24; visible: eyebrow.visible }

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

    // ── volume bar (same look as Main.qml's volume peek) ────────
    Item {
        id: volumeBar
        x: Theme.pagePadX
        width: root.width - Theme.pagePadX * 2
        height: 20
        property bool shown: false
        y: root.height - 14 - height + (shown ? 0 : 12)
        opacity: shown ? 1 : 0
        Behavior on opacity { NumberAnimation { duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
        Behavior on y { NumberAnimation { duration: 320; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
        readonly property int vol: root.shownVolume !== null ? root.shownVolume : 0

        function peek() { shown = true; volumeTimer.restart() }
        Timer { id: volumeTimer; interval: 750; onTriggered: volumeBar.shown = false }

        Rectangle {
            anchors.left: parent.left
            anchors.right: volumeLabel.left
            anchors.rightMargin: 16
            anchors.verticalCenter: parent.verticalCenter
            height: 2
            color: Theme.paperFaint
            Rectangle {
                height: parent.height
                width: parent.width * volumeBar.vol / 100
                color: Theme.paper
                Behavior on width { NumberAnimation { duration: 220; easing.type: Easing.Bezier; easing.bezierCurve: Theme.easeOut } }
            }
        }
        MetaLabel {
            id: volumeLabel
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            width: Math.max(64, implicitWidth)
            horizontalAlignment: Text.AlignRight
            text: "VOL " + volumeBar.vol
        }
    }
}
