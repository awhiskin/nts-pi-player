import QtQuick
import "."

// .meta-label — small-caps metadata recipe used across the chrome,
// eyebrows, list numbers, progress times and loading labels.
Text {
    font.family: Theme.display
    font.weight: Font.DemiBold
    font.pixelSize: 14
    font.capitalization: Font.AllUppercase
    font.features: { "tnum": 1 }
    color: Theme.paperStrong
    renderType: Text.QtRendering
}
