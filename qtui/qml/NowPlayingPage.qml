import QtQuick
import "."

// Hero Now Playing page (.np-content). Reads Store.np directly.
Item {
    id: root
    property real vmin: Math.min(width, height) / 100
    readonly property var np: Store.np
    readonly property bool isLive: np.card_kind === "live"
    readonly property bool isLoading: np.state === "loading"
    readonly property var ts: {
        if (np.state === "idle") return Store.titleAndSub("Nothing playing", "")
        if (np.state === "error") return Store.titleAndSub(np.error_message || "Error", "")
        return Store.titleAndSub(np.title || "Loading…", np.subtitle)
    }
    readonly property bool showProgress: np.state === "playing" && !np.is_live
                                         && !!np.duration && np.duration > 0
                                         && np.elapsed !== null && np.elapsed !== undefined

    function eyebrowText() {
        if (np.state === "idle") return "STANDBY"
        if (np.state === "loading") return "LOADING"
        if (np.state === "error") return "ERROR"
        if (np.state === "playing") {
            if (np.paused) return "PAUSED"
            if (np.card_kind === "live") return "ON AIR"
            if (np.card_kind === "mixtape") return "INFINITE MIXTAPE"
            return ""
        }
        return String(np.state).toUpperCase()
    }

    PatternBg { anchors.fill: parent; visible: np.state === "idle" }
    ArtImage {
        anchors.fill: parent
        source: (np.state !== "idle" && np.state !== "error" && np.artwork) ? np.artwork : ""
    }
    Rectangle { anchors.fill: parent; color: "black"; opacity: Theme.scrim }

    Column {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.margins: 28
        spacing: 0

        Eyebrow {
            status: root.eyebrowText()
            timeRange: root.isLive ? (np.time_range || "") : ""
            location: root.isLive ? (np.location || "") : ""
            showPip: root.isLive
            pulsing: root.isLive && np.state === "playing" && !np.paused
            loading: root.isLoading
        }
        Item { width: 1; height: 24; visible: root.eyebrowText() !== "" || (root.isLive && (np.time_range || np.location)) }

        Text {
            width: parent.width
            // margin-left: -0.04em to flush the glyph side-bearing
            x: -px * 0.04
            text: root.ts.main
            font.family: Theme.display
            font.weight: Font.Black
            readonly property real px: Theme.clampV(64, 13, 90, root.vmin)
            font.pixelSize: px
            font.letterSpacing: -0.045 * px
            lineHeight: 0.86
            wrapMode: Text.WordWrap
            color: Theme.paper
        }
        Text {
            topPadding: 10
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
        Column {
            visible: root.showProgress
            width: parent.width
            topPadding: 16
            spacing: 6
            Rectangle {
                width: parent.width; height: 4
                color: Theme.paperFaint
                Rectangle {
                    height: parent.height
                    color: Theme.accent
                    width: root.showProgress ? parent.width * Math.min(1, np.elapsed / np.duration) : 0
                    Behavior on width { NumberAnimation { duration: 600 } }
                }
            }
            Item {
                width: parent.width; height: el.height
                MetaLabel { id: el; text: Store.formatElapsed(np.elapsed); color: Theme.paperDim }
                MetaLabel { anchors.right: parent.right; text: Store.formatElapsed(np.duration); color: Theme.paperDim }
            }
        }
    }
}
