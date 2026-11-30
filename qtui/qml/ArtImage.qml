import QtQuick
import "."

// background-size: cover artwork that keeps showing the previous image
// until the next one has decoded, so fast scrolling never flashes to
// black. Two Image buffers: the incoming one fades in on top of the
// outgoing one once it's Ready, so a swap is a short crossfade instead of
// a hard cut (which reads as a flicker when it lands mid page-fade).
//
// Decoded at roughly the screen size (sourceSize). Full-resolution NTS
// artwork decoding is the main source of jank on a Pi. The decode size
// is fixed (see Theme.artDecodeWidth) so resizing the item never
// triggers a re-decode, and so every ArtImage/Prefetch shares the same
// pixmap-cache key.
Item {
    id: root
    property string source: ""
    property int decodeWidth: Theme.artDecodeWidth
    property int fadeMs: 220
    readonly property bool hasImage: shown !== null
    property Image shown: null
    property Image previous: null

    clip: true

    function _other() { return shown === a ? b : a }

    function _show(img) {
        if (shown === img) return
        previous = shown
        shown = img
        img.z = 1
        if (previous) previous.z = 0
        // Appear at once when there's nothing underneath to fade from, or
        // when we're off screen (e.g. Now Playing while a channel page is
        // up). A crossfade started off screen would still be running when
        // the page fades in, flashing the previous artwork.
        if (!previous || !root.visible) {
            fade.stop()
            img.opacity = 1
            previous = null
            return
        }
        fade.stop()
        img.opacity = 0
        fade.target = img
        fade.start()
    }

    function _load() {
        if (!source) {
            fade.stop()
            shown = null; previous = null
            a.source = ""; b.source = ""
            return
        }
        if (shown && shown.source.toString() === source) return
        // The buffer we're about to reuse may still be fading out under
        // the current one: finish that fade first so it isn't blanked
        // while partly visible.
        if (fade.running) { fade.stop(); shown.opacity = 1; previous = null }
        const target = _other()
        target.source = source
        if (target.status === Image.Ready) _show(target)
    }

    onSourceChanged: _load()
    Component.onCompleted: _load()

    NumberAnimation {
        id: fade
        property: "opacity"
        from: 0; to: 1
        duration: root.fadeMs
        easing.type: Easing.OutQuad
        onFinished: root.previous = null
    }

    component Buf: Image {
        anchors.fill: parent
        fillMode: Image.PreserveAspectCrop
        asynchronous: true
        cache: true
        smooth: true
        sourceSize.width: root.decodeWidth
        // The outgoing image stays drawn underneath until the fade ends.
        visible: root.shown === this || root.previous === this
        onStatusChanged: {
            if (status === Image.Ready && source.toString() === root.source)
                root._show(this)
            else if (status === Image.Error && source.toString() === root.source)
                root.shown = null
        }
    }
    Buf { id: a }
    Buf { id: b }
}
