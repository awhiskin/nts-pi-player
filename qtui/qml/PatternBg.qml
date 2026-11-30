import QtQuick
import "."

// Tiled NTS wordmark backdrop (frontend/idle-pattern.svg, pre-rendered).
Rectangle {
    property int tile: 180
    color: Theme.inkSoft
    Image {
        anchors.fill: parent
        source: "assets/idle-pattern.png"
        sourceSize: Qt.size(parent.tile, parent.tile)
        fillMode: Image.Tile
        smooth: true
    }
}
