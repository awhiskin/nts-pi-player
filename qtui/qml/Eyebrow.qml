import QtQuick
import "."

// pip/spinner + STATUS · 13:00 - 15:00 · LONDON
Row {
    id: root
    property string status: ""
    property string timeRange: ""
    property string location: ""
    property bool showPip: false
    property bool pulsing: false
    property bool loading: false

    spacing: 0
    visible: status !== "" || timeRange !== "" || location !== "" || showPip || loading

    LivePip {
        anchors.verticalCenter: parent.verticalCenter
        visible: root.showPip && !root.loading
        pulsing: root.pulsing
    }
    Spinner {
        anchors.verticalCenter: parent.verticalCenter
        visible: root.loading
        width: 10; height: 10; ring: 1.5
    }
    Item { width: 8; height: 1; visible: (root.showPip && !root.loading) || root.loading }
    MetaLabel { text: root.status; visible: text !== "" }
    MetaLabel { text: " · "; font.weight: Font.Black; visible: root.timeRange !== "" }
    MetaLabel { text: root.timeRange; visible: text !== "" }
    MetaLabel { text: " · "; font.weight: Font.Black; visible: root.location !== "" }
    MetaLabel { text: root.location; visible: text !== "" }
}
