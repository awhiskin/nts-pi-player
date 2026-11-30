import QtQuick
import "."

Item {
    id: root
    property string label: "LOADING"
    Column {
        anchors.centerIn: parent
        spacing: 16
        Spinner { anchors.horizontalCenter: parent.horizontalCenter; width: 28; height: 28 }
        MetaLabel {
            anchors.horizontalCenter: parent.horizontalCenter
            text: root.label
            color: Theme.paperDim
        }
    }
}
