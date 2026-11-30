import QtQuick
import "."

// 8px accent dot with an expanding ring pulse (pip-pulse keyframes).
// pulsing=false → static dim dot (.live-pip.idle).
Item {
    id: root
    property bool pulsing: true
    implicitWidth: 8; implicitHeight: 8

    Rectangle {
        id: ring
        anchors.centerIn: parent
        width: 8; height: 8; radius: width / 2
        color: Theme.accent
        visible: root.pulsing && root.visible
        opacity: 0
        ParallelAnimation {
            running: ring.visible
            loops: Animation.Infinite
            NumberAnimation { target: ring; property: "scale"; from: 1; to: 3.5; duration: 1600; easing.type: Easing.InOutQuad }
            NumberAnimation { target: ring; property: "opacity"; from: 0.55; to: 0; duration: 1600; easing.type: Easing.InOutQuad }
        }
    }
    Rectangle {
        anchors.fill: parent
        radius: width / 2
        color: root.pulsing ? Theme.accent : Theme.paperSoft
    }
}
