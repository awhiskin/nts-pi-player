pragma Singleton
import QtQuick

// Design tokens ported 1:1 from frontend/style.css (:root custom
// properties). Sizes are CSS pixels; run.sh sets QT_SCALE_FACTOR=1.5 to
// match Chromium's --force-device-scale-factor, so the layout is the
// same 853x480 logical canvas the web UI was designed against.
QtObject {
    readonly property color ink: "#0a0a0a"
    readonly property color inkSoft: "#181818"
    readonly property color paper: "#f4f1ea"
    readonly property color paperStrong: Qt.rgba(244/255, 241/255, 234/255, 0.85)
    readonly property color paperDim: Qt.rgba(244/255, 241/255, 234/255, 0.65)
    readonly property color paperSoft: Qt.rgba(244/255, 241/255, 234/255, 0.4)
    readonly property color paperFaint: Qt.rgba(244/255, 241/255, 234/255, 0.18)
    readonly property color accent: "#ff6a1f"

    readonly property string display: Qt.fontFamilies().indexOf("Inter") >= 0
                                      ? "Inter" : "Helvetica Neue"

    // Width every piece of artwork is decoded at. Main.qml sets it once
    // from the stage size. It must NOT follow an item's own size: the NP
    // passive/interactive transition animates the page size, and a moving
    // sourceSize makes Qt re-decode (and blank) every image on every frame.
    property int artDecodeWidth: 853

    readonly property int pagePadX: 56
    readonly property int chromeH: 48

    // List-row geometry (--list-row-*)
    readonly property int rowPadY: 9
    readonly property int rowPadYOn: 18
    readonly property int rowGap: 4
    readonly property int titleH: 26
    readonly property int titleHOn: 42
    readonly property int metaH: 12

    // Background scrims. The CSS also applies grayscale/contrast/saturate
    // filters to artwork; those are skipped here (each would need an
    // offscreen shader pass per image). brightness(0.75) on list pages
    // is folded into a heavier scrim instead.
    readonly property real scrim: 0.45
    readonly property real listScrim: 0.59

    // cubic-bezier(0.2, 0.8, 0.2, 1) — var(--ease-out)
    readonly property var easeOut: [0.2, 0.8, 0.2, 1, 1, 1]
    // cubic-bezier(0.7, 0, 0.2, 1) — carousel page slide
    readonly property var easeSlide: [0.7, 0, 0.2, 1, 1, 1]

    // CSS clamp(min, vmin * k, max) helper.
    function clampV(minPx, vminK, maxPx, vmin) {
        return Math.max(minPx, Math.min(maxPx, vmin * vminK))
    }
}
