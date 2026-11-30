import QtQuick

// Warms Qt's pixmap cache for artwork the user is about to land on.
// Must use the same decodeWidth as the ArtImage that will show it so
// the cache key (url + size) matches.
Item {
    property var urls: []
    property int decodeWidth: 853
    visible: false
    Repeater {
        model: parent.urls
        Image {
            source: modelData || ""
            asynchronous: true
            cache: true
            sourceSize.width: decodeWidth
        }
    }
}
