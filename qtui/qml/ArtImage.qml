import QtQuick

// background-size: cover artwork that keeps showing the previous image
// until the next one has decoded, so fast scrolling never flashes to
// black. Two Image buffers, swapped on Ready. Decoded at roughly the
// displayed size (sourceSize) — full-resolution NTS artwork decoding is
// the main source of jank on a Pi.
Item {
    id: root
    property string source: ""
    property int decodeWidth: Math.max(width, height)
    readonly property bool hasImage: shown !== null
    property Image shown: null

    clip: true

    function _other() { return shown === a ? b : a }

    function _load() {
        if (!source) {
            shown = null
            a.source = ""; b.source = ""
            return
        }
        if (shown && shown.source.toString() === source) return
        const target = _other()
        target.source = source
        if (target.status === Image.Ready) shown = target
    }

    onSourceChanged: _load()
    Component.onCompleted: _load()

    component Buf: Image {
        anchors.fill: parent
        fillMode: Image.PreserveAspectCrop
        asynchronous: true
        cache: true
        smooth: true
        sourceSize.width: root.decodeWidth
        visible: root.shown === this
        onStatusChanged: {
            if (status === Image.Ready && source.toString() === root.source)
                root.shown = this
            else if (status === Image.Error && source.toString() === root.source)
                root.shown = null
        }
    }
    Buf { id: a }
    Buf { id: b }
}
